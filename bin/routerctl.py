#!/usr/bin/env python3
"""routerctl: the deterministic side of the Claude Code router. macOS and Windows. Python stdlib only."""
import argparse, ast, html, json, os, queue, re, shlex, shutil, signal, subprocess, sys, tempfile, threading, time, unicodedata, urllib.parse
import importlib.util
from contextlib import contextmanager
from pathlib import Path


def _lazy_import(name):
    """import a module on first attribute use (importlib.util.LazyLoader), so commands that never touch
    it (most of them) skip its import cost: urllib.request alone was 25 ms of every call."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.find_spec(name)
    spec.loader = importlib.util.LazyLoader(spec.loader)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    parent, _, child = name.rpartition(".")
    if parent:
        setattr(sys.modules[parent], child, module)
    return module


getpass, hashlib, plistlib, sqlite3 = (_lazy_import(n) for n in ("getpass", "hashlib", "plistlib", "sqlite3"))
_lazy_import("urllib.request")

import fcntl


HOME = Path(__file__).resolve().parent.parent
STATE = HOME / "state"
CONFIG = HOME / "config" / "router.json"
ITEMS, WORKERS, PROMPTS, LAUNCH = (STATE / d for d in ("items", "workers", "prompts", "launch"))
REPORTED, DIALOG, STARTUP = STATE / "reported", STATE / "dialog", STATE / "startup"
DONE, CLOSING = STATE / "done", STATE / "closing"  # DONE report sent / turn ended after it: close the window
TYPED = STATE / "typed"  # how far the typed hook has read each worker's transcript (bin/typed_hook.py)
SIGNINS = STATE / "signin"  # sign-in pages (visible path) and each worker's last `signin`
TASKS = STATE / "tasks"  # each task's text as dispatched, so a retry in a fresh window gets the same task
RESULTS, MAX_RESULTS = STATE / "results.json", 10  # the Results tab: the newest answers and finished tasks
EVENTS, CURSOR = STATE / "events.jsonl", STATE / "watch.cursor"
WATCHING = STATE / "watch.alive"  # touched by `watch` each cycle: the router is watching its workers
PROJECTS, CHAT, OVERRIDE, PRESENT = (STATE / f for f in ("projects.json", "operator_chat", "away_override", "present"))
BACKSTOP = STATE / "backstop.json"  # when the last backstop text went out, limits already texted, back texts due
SENT_TEXTS = STATE / "sent_texts.json"  # outbound texts sent recently, so iMessage self-chat never echoes back as inbound
IMESSAGE_ROWID = STATE / "imessage_last_rowid"  # last iMessage ROWID read by the daemon's inbound poller
TELEGRAM_OFFSET = STATE / "telegram_offset"  # next Telegram getUpdates offset
ROUTER_PID = STATE / "router.pid"  # pid and tty of the running router process (agy or claude)
LEARNINGS = STATE / "learnings.jsonl"  # durable post-task evaluation & self-heal log
SELF_HEAL_STATE = STATE / "self-heal.json"  # fingerprint cooldowns & active self-heal tasks
SELF_HEAL_DEFAULTS = {
    "self_heal": True,
    "self_heal_cooldown_seconds": 3600,
    "self_heal_max_concurrent": 1,
    "self_heal_recurrence_threshold": 3,
    "self_heal_model": "gemini-4-neon-high",
}
AGY_SLEEP_GAP = float(os.environ.get("ROUTER_AGY_SLEEP_GAP") or 30.0)  # macOS sleep/wake poll jump threshold
BACKSTOP_GAP = 600  # at most one backstop text in this many seconds; the rest wait and go out as one summary
MAC = True
SELF_HEAL_REPO = "AgentRouter-Mac"  # bounded Tier 2 self-heal target repository
PY_CMD = "python3"


ROUTER_WINDOW = "router"
ROUTER_SCHEME = "One Half Dark"
ROUTER_WINDOW_FILE = STATE / "router-window.json"
WORKER_ITERM_WINDOW_FILE = STATE / "worker-iterm-window.json"
WORKER_ITERM_WINDOW_LOCK = STATE / "worker-iterm-window.lock"
ENGINE_CHOICES = ["agy", "claude"]
DEFAULT_ENGINE = "agy"
AGY_MODEL_ALIASES = {
    "low": "gemini-4-neon-low",
    "medium": "gemini-4-neon-medium",
    "high": "gemini-4-neon-high",
    "xhigh": "gemini-4-neon-xhigh",
    "neon": "gemini-4-neon-high",
    "carbon": "gemini-4-carbon-high",
    "hydrogen": "gemini-4-hydrogen-high",
    "opus": "claude-opus-5-5-high",
    "sonnet": "claude-sonnet-5-5-high",
    "orchestrator": "gemini-pro-orchestrator-neon",
    "orchestrator-neon": "gemini-pro-orchestrator-neon",
    "orchestrator-carbon": "gemini-pro-orchestrator",
    "orchestrator-argon": "gemini-pro-orchestrator-argon",
}
# dual-model Orchestrator presets start in read-only Plan Mode where agy's PreToolUse hook denies
# edit_file/write_file. Map them to their direct execution model for autonomous non-plan router tasks.
AGY_ORCHESTRATOR_EXEC_MAP = {
    "orchestrator": "gemini-4-neon-high",
    "orchestrator-neon": "gemini-4-neon-high",
    "gemini-pro-orchestrator-neon": "gemini-4-neon-high",
    "orchestrator-carbon": "gemini-4-carbon-high",
    "gemini-pro-orchestrator": "gemini-4-carbon-high",
    "orchestrator-argon": "gemini-4-neon-high",
    "gemini-pro-orchestrator-argon": "gemini-4-neon-high",
}
PLUGIN = "{0}@claude-plugins-official"
CLAUDE_JSON = Path(os.environ.get("ROUTER_CLAUDE_JSON") or Path.home() / ".claude.json")
AGY_SETTINGS = Path(os.environ.get("ROUTER_AGY_SETTINGS") or Path.home() / ".gemini" / "antigravity-cli" / "settings.json")
AGY_GLOBAL_HOOKS = Path(os.environ.get("ROUTER_AGY_HOOKS") or Path.home() / ".gemini" / "config" / "hooks.json")
AGY_MCP_CONFIG = Path(os.environ.get("ROUTER_AGY_MCP") or Path.home() / ".gemini" / "config" / "mcp_config.json")
FAKE_START = os.environ.get("ROUTER_FAKE_START", "")  # selftest: "ok" or "dead" stands in for a new window's claude
QUIET = os.environ.get("ROUTER_QUIET") == "1"  # selftest: no notifications, window raises, or texts
MIN_CLAUDE = (2, 1, 236)
# Set by Claude Code for its own child processes. If the router or a worker inherits them (for example when a
# Claude session's Bash runs `start` or first opens the terminal app), Claude Code treats the new session as a
# child: it is left out of the local session list, so `SendMessage` to `router` cannot find it after a restart.
SESSION_VARS = ("CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SESSION_ID",
                "CLAUDE_CODE_CHILD_SESSION", "CLAUDE_CODE_SESSION_ATTENDED", "CLAUDE_CODE_MESSAGING_SOCKET",
                "CLAUDE_CODE_MESSAGING_TOKEN", "CLAUDE_CODE_BRIDGE_SESSION_ID", "CLAUDE_CODE_EXECPATH",
                "CLAUDE_CODE_SSE_PORT")
TERM_PROGRAMS = {"iTerm": "iTerm.app", "iTerm2": "iTerm.app", "Terminal": "Apple_Terminal"}
# source file -> installed file. ROUTER.md becomes the install's CLAUDE.md, so a session in the source folder is not the router.
SOURCE_FILES = {"ROUTER.md": "CLAUDE.md", "AGENTS.md": "AGENTS.md", "README.md": "README.md",
                "start-router.command": "start-router.command",
                "bin/routerctl.py": "bin/routerctl.py", "config/worker-protocol.md": "config/worker-protocol.md",
                "bin/typed_hook.py": "bin/typed_hook.py", "bin/signin_hook.py": "bin/signin_hook.py",
                "bin/signin_browser.py": "bin/signin_browser.py",
                "bin/agy_statusline.py": "bin/agy_statusline.py",
                "bin/agy_shims/git": "bin/agy_shims/git",
                "bin/agy_shims/outcap": "bin/agy_shims/outcap",
                "bin/agy_shims/outcap.py": "bin/agy_shims/outcap.py",
                # cached-bytecode entry shim and lazily loaded selftest module
                "bin/_rc.py": "bin/_rc.py", "bin/routerctl_selftest.py": "bin/routerctl_selftest.py",
                "config/agy-rules/whole-task.md": "config/agy-rules/whole-task.md",
                "config/agy-rules/answer-questions-first.md": "config/agy-rules/answer-questions-first.md",
                "config/agy-rules/report-to-router.md": "config/agy-rules/report-to-router.md",
                "config/agy-rules/parallel-execution.md": "config/agy-rules/parallel-execution.md",
                "config/agy-rules/router-skills-index.md": "config/agy-rules/router-skills-index.md",
                "config/agy-rules/learned-fast-execution.md": "config/agy-rules/learned-fast-execution.md",
                "config/agy-rules/task-progress.md": "config/agy-rules/task-progress.md",
                "config/agy-rules/pr-merge-policy.md": "config/agy-rules/pr-merge-policy.md"}
# Narrow single-topic methods are on-demand skills (config/agy-skills/<name>/SKILL.md), installed into agy's
# global skills folder, so the always-on rules stay inside agy's rules budget.
AGY_SKILL_NAMES = ("swarm-under-router",)
SOURCE_FILES.update({f"config/agy-skills/{n}/SKILL.md": f"config/agy-skills/{n}/SKILL.md" for n in AGY_SKILL_NAMES})
# Standing agy rules copied by install into agy's global rules folder, loaded in every conversation.
AGY_RULES = Path(os.environ.get("ROUTER_AGY_RULES") or Path.home() / ".gemini" / "config" / "rules")

LEVELS = ["manual", "edits", "auto", "full"]
# The router picks a model and an effort level for each task from how difficult it is, and starts the window on
# them: `claude --model` and `claude --effort`. Weakest to strongest.
MODELS = ["sonnet", "opus", "fable"]
EFFORTS = ["low", "medium", "high", "xhigh", "max"]
# Watching: `watch` under the router's Monitor is how the router hears of items. The router's Stop hook refuses
# to end a turn while workers hold tasks and no watch runs. If none has run for WATCH_GRACE seconds anyway (the
# router is down or stuck), the daemon files an item for `router`, which alerts the operator and is texted.
WATCH_GRACE = float(os.environ.get("ROUTER_WATCH_GRACE") or 180)
DONE_GRACE = float(os.environ.get("ROUTER_DONE_GRACE") or 180)  # a verified DONE the router has not filed by then
WATCHED_STATES = ("spawning", "running", "waiting", "blocked", "stuck", "failed")
# a worker that holds a task and sits idle with no report since its turn ended gets one CHECK message
# from the router after IDLE_NUDGE seconds, and at most one every NUDGE_GAP seconds after that.
IDLE_NUDGE = float(os.environ.get("ROUTER_IDLE_NUDGE") or 300)
NUDGE_GAP = float(os.environ.get("ROUTER_NUDGE_GAP") or 1200)
# a window closed seconds after its DONE turn ended, so the operator had no time to read the answer or type
# a follow-up, and words typed then were lost with the window. It now stays open DONE_CLOSE seconds after its last
# turn ends, OPERATOR_CLOSE seconds after the operator last typed in it, and is never closed during a turn.
DONE_CLOSE = float(os.environ.get("ROUTER_DONE_CLOSE") or 120)
OPERATOR_CLOSE = float(os.environ.get("ROUTER_OPERATOR_CLOSE") or 600)
# a window closed 10 minutes after DONE while an LLM model test the operator had ordered in it ran as
# background jobs, and the test was lost. A window is now not closed while background jobs it started still run, or
# while its last message says it is waiting on work and will report back (until WAIT_LATE seconds past the time it
# gave), at most JOB_HOLD seconds after its last turn ended. Work the operator ordered in it after DONE is tracked
# (window_work) until it ends: its result goes to the Results tab and the router (TALK), or LOST if the window closes.
JOB_HOLD = float(os.environ.get("ROUTER_JOB_HOLD") or 4 * 3600)
WAIT_LATE = float(os.environ.get("ROUTER_WAIT_LATE") or 1800)
# what the operator works out with a worker in its own window reached neither the router nor the Results
# tab. The worker's Stop hook now records each turn the operator typed there (their words and the worker's final
# answer) in the Results tab, one entry per conversation: turns less than TALK_STRETCH seconds apart in the same
# session. Once the conversation has been quiet TALK_QUIET seconds, the daemon raises one TALK event, and the router
# prints its one line. No worker cooperation is needed, so windows started before this change are covered too.
TALK_QUIET = float(os.environ.get("ROUTER_TALK_QUIET") or 120)
TALK_STRETCH, TALK_KEEP, TALK_CHARS = OPERATOR_CLOSE, 20, 20_000  # a conversation; exchanges kept; answer chars kept
MODES = {"manual": "default", "edits": "acceptEdits", "auto": "auto", "full": "bypassPermissions"}
POLICY = {
    "manual": "Send a plan to router as NEEDS_INPUT before changing anything. Escalate every choice.",
    "edits": "Edit freely inside this project. Escalate choices with materially different results.",
    "auto": "Decide reversible choices. Escalate under working rule 2.",
    "full": "Decide everything you can. Escalate only irreversible actions, actions outside this machine, and credentials. List your decisions in the report.",
}
# Worker window background color and the marker the router prints beside that worker's name, so the operator can
# match a message to its window. Each background is its marker's average color as Apple Color Emoji draws it, so
# window and marker match. Only markers light enough for the dark text of Terminal's default profile are used; no
# circles, because the operator's message labels already use them. Each live worker gets the first color no other
# live worker has, so two windows of one project never share a color.
COLORS = {"yellow": ("#f7c617", "🟨"), "orange": ("#ff951a", "🟧"), "green": ("#18b817", "🟩"),
          "blue": ("#71d3f2", "🩵"), "pink": ("#f8a2c7", "🌸")}
# Calibrated iTerm2 tab-bar RGB + uniform subtle light-tinted terminal background (perceptually matched lightness
# across all 5 colors so active solid tabs and inactive tinted tabs share even visual weight, dark text polarity,
# and clean contrast for iTerm2's orange "working" subtitle, paired with crisp Light Mode terminal bodies).
# Keys match COLORS (blue = cyan 🩵, pink = pink/magenta 🌸).
ITERM_TAB_COLORS = {
    "yellow": ((244, 218, 128), "#fdf9ea"),
    "orange": ((249, 200, 152), "#fdf4ec"),
    "green":  ((156, 224, 178), "#eff9f2"),
    "blue":   ((150, 216, 238), "#eef7fb"),
    "pink":   ((246, 192, 220), "#fcf0f6"),
}
# High-contrast pulse RGBs for iTerm2 tab flashing (alternates with the tab's base color when done, failed, or waiting).
ITERM_TAB_FLASH_COLORS = {
    "done":     (22, 163, 74),
    "failed":   (228, 56, 56),
    "question": (228, 56, 56),
}
# Per-(kind, base_color) overrides when the default pulse hue matches the tab's own base hue (e.g. green tab on DONE).
ITERM_TAB_FLASH_COLOR_OVERRIDES = {
    ("done", "green"): (6, 118, 52),
}
ITERM_TAB_FLASH_INTERVAL = float(os.environ.get("ROUTER_ITERM_FLASH_INTERVAL") or 0.85)
ITERM_TAB_TITLE_MAX = 26
ITERM_WORKER_PROFILE_BASE = "Router Worker"
ITERM_DYNAMIC_PROFILES_DIR = Path(
    os.environ.get("ROUTER_ITERM_DYNAMIC_PROFILES_DIR")
    or Path.home() / "Library" / "Application Support" / "iTerm2" / "DynamicProfiles"
)
ITERM_DYNAMIC_PROFILES_FILE = "agent-router-mac-workers.json"
ITERM_WORKER_FG = "#14181f"
ITERM_WORKER_BOLD = "000000"
ITERM_WORKER_CURSOR = "#14181f"
# Light-mode calibrated ANSI 0-15 palette so colored and bright CLI output stays crisp on light tinted backgrounds.
ITERM_WORKER_ANSI = (
    "#14181f", "#b82e24", "#147a38", "#8f6200", "#1d4ed8", "#9333ea", "#0e7490", "#4b5563",
    "#6b7280", "#dc2626", "#15803d", "#a16207", "#2563eb", "#a855f7", "#0891b2", "#1f2937",
)
DIALOG_KINDS = {"PERMISSION", "FORM", "LOGIN_DIALOG"}
# A failed or stopped task is retried by the router without asking: up to MAX_RESUMES resumes in a window, then
# up to MAX_FRESH fresh windows with MAX_RESUMES resumes each. Only then does the operator hear about it.
RETRY_KINDS = {"FAILED", "SILENT_STOP"}
WINDOW_KINDS = DIALOG_KINDS | {"LOGIN", "STARTUP_BLOCKED"}  # the operator settles these in the worker's own window
MAX_RESUMES, MAX_FRESH = 2, 1
MAX_RETRIES = MAX_RESUMES * (MAX_FRESH + 1) + MAX_FRESH
RESUME_WAIT = (30, 60)  # seconds before resume 1 and 2 in a window, so a short API or network outage can clear
# A turn that a dropped connection ended (for example during a brief network interruption) is resumed
# by the StopFailure hook itself: after AUTO_WAIT seconds, if the session is still idle, it types `continue` into the
# window. At most AUTO_RESUMES times per window in AUTO_WINDOW seconds; after that it files a FAILED item as before.
NETWORK_ERRORS = ("EPROTO", "TLS handshake failed", "Connection lost mid-response", "The response stopped arriving")
AUTO_RESUMES, AUTO_WINDOW = 2, 600
AUTO_WAIT = float(os.environ.get("ROUTER_AUTORESUME_WAIT") or 30)
AUTO_NOTE_SECONDS = 3600  # how long the queue shows an automatic resume
# Transcript entries that mean the session is working again. Title, mode, snapshot, and timing entries do not.
ACTIVITY = {"user", "assistant", "queue-operation", "api-request", "attachment", "progress"}
KIND_WORDS = {"NEEDS_INPUT": "has a question for you", "BLOCKED": "is blocked and cannot continue without you",
              "FAILED": "failed", "LOGIN": "needs you to sign in",
              "PERMISSION": "is waiting for you to approve a permission prompt", "FORM": "has an input form open",
              "LOGIN_DIALOG": "needs you to sign in in a browser", "STARTUP_BLOCKED": "could not finish starting",
              "SILENT_STOP": "stopped without reporting"}
HOOK_KINDS = {"permission": ("PERMISSION", "Permission prompt is open"),
              "elicitation": ("FORM", "MCP input form is open"),
              "url": ("LOGIN_DIALOG", "MCP server needs a browser sign-in")}
STACK = {"package.json": "node", "pyproject.toml": "python", "requirements.txt": "python", "go.mod": "go",
         "Cargo.toml": "rust", "build.gradle": "gradle", "build.gradle.kts": "gradle", "wrangler.toml": "cloudflare",
         "wrangler.jsonc": "cloudflare", "Package.swift": "swift"}


def read(path):
    return path.read_text(encoding="utf-8", errors="replace")


def write(path, text, mode=None):
    """Write text to a file in one rename, so no reader ever sees a half-written file.
    When mode (e.g. 0o600) is set, the temp file is created with that mode before atomic replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    if mode is not None and os.name != "nt":
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            os.chmod(str(tmp), mode)
        except OSError:
            pass
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    else:
        with open(tmp, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
    _replace_atomic(tmp, path)


def cfg():
    return json.loads(read(CONFIG))


def engine_name(conf=None):
    """Which CLI runs the router and its workers: 'agy' (Antigravity CLI) or 'claude' (Claude Code)."""
    try:
        c = conf if conf is not None else cfg()
    except (OSError, ValueError):
        c = {}
    return c.get("engine") or DEFAULT_ENGINE


def agy_bin():
    """Path to the agy binary: ROUTER_AGY / ~/.local/bin/agy, else PATH."""
    if AGY.exists():
        return AGY
    found = shutil.which("agy")
    return Path(found) if found else AGY


def resolve_agy_model(name):
    """Map a short alias (low, medium, high, xhigh, neon, carbon, hydrogen, opus, sonnet, orchestrator-*) or full ID
    to an agy model. Returns "" for default/none/auto so agy is invoked without --model and uses its configured default."""
    s = str(name or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low in ("default", "none", "auto"):
        return ""
    if low in AGY_MODEL_ALIASES:
        return AGY_MODEL_ALIASES[low]
    sl = slug(s) if " " in s else low
    if sl in AGY_MODEL_ALIASES:
        return AGY_MODEL_ALIASES[sl]
    return slug(s) if " " in s else s


def agy_non_plan_model(name):
    """Map Plan-Mode Orchestrator presets to their direct execution model for autonomous router workers."""
    s = str(name or "").strip()
    if not s:
        return s
    return AGY_ORCHESTRATOR_EXEC_MAP.get(slug(s)) or AGY_ORCHESTRATOR_EXEC_MAP.get(s.lower()) or s


def router_agy_model(conf=None):
    """The agy model the router session itself runs on."""
    c = conf if conf is not None else cfg()
    m = str(c.get("router_model") or "").strip()
    if not m or m.lower() in ("opus", "sonnet", "fable", "default"):
        dm = agy_non_plan_model(agy_default_model())
        return dm if dm not in ("", "default") else "gemini-4-neon-high"
    return resolve_agy_model(m)


def router_label(conf=None):
    return "Router" if engine_name(conf) == "agy" else "Claude router"


def setup_dirs():
    for d in (STATE, ITEMS, WORKERS, PROMPTS, LAUNCH, REPORTED, DIALOG, STARTUP, DONE, CLOSING, TASKS, TYPED, SIGNINS):
        d.mkdir(parents=True, exist_ok=True)


LOCK_TIMEOUT = float(os.environ.get("ROUTER_LOCK_TIMEOUT") or 10.0)


def acquire(handle, block=True, timeout=None):
    fcntl.flock(handle, fcntl.LOCK_EX | (0 if block else fcntl.LOCK_NB))


def release(handle):
    pass


@contextmanager
def lock():
    with open(STATE / ".lock", "a+") as f:
        acquire(f)
        try:
            yield
        finally:
            release(f)


def _replace_atomic(tmp, target):
    """Atomically replace target with tmp, retrying brief Windows PermissionError (WinError 5/32) sharing locks."""
    delay = 0.02
    for attempt in range(10):
        try:
            os.replace(tmp, target)
            return
        except PermissionError:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass
            raise
            time.sleep(delay)
            delay = min(delay * 1.5, 0.2)


def save(path, data):
    tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
    write(tmp, json.dumps(data, indent=1))
    _replace_atomic(tmp, path)


def load(path, default=None):
    try:
        return json.loads(read(path))
    except (OSError, ValueError):
        return default


def emit(kind, item, more=""):
    with open(EVENTS, "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps({"t": int(time.time()), "type": kind, "id": item["id"],
                            "worker": item["worker"], "kind": item["kind"], **({"more": more} if more else {})}) + "\n")


def withdraw(ids, why):
    """Items the daemon closed because they are no longer needed: the router tells the operator they are withdrawn."""
    for i in ids:
        item = load(item_file(i))
        emit("WITHDRAWN", item, "texted" if item.get("texted") else "")
        daemon_log(f"item {i} ({item['worker']} {item['kind']}) withdrawn: {why}")


def next_id(name):
    p = STATE / name
    n = int(read(p)) + 1 if p.exists() else 1
    write(p, str(n))
    return n


ITEMS_ARCHIVE_AGE = float(os.environ.get("ROUTER_ITEMS_ARCHIVE_AGE") or 3600)


def items_archive_dir():
    """closed items older than ITEMS_ARCHIVE_AGE live in state/items/closed/, so items() (run 3 times per
    5-second daemon tick) reads only the open and recently closed ones instead of every closed item ever filed."""
    return ITEMS / "closed"


def item_file(item_id):
    """The item's file: state/items/<id>.json, or its archived copy in state/items/closed/."""
    p = ITEMS / f"{item_id}.json"
    if p.exists():
        return p
    a = items_archive_dir() / f"{item_id}.json"
    return a if a.exists() else p


def items(open_only=True):
    paths = list(ITEMS.glob("*.json"))
    if not open_only and items_archive_dir().is_dir():
        paths += list(items_archive_dir().glob("*.json"))
    out = [load(p) for p in paths]
    out = [i for i in out if i and (i["state"] == "open" or not open_only)]
    return sorted(out, key=lambda i: i["id"])


def archive_closed_items(min_age=None, now=None):
    """Move closed items whose file has not changed for min_age seconds into state/items/closed/. Returns the count."""
    min_age = ITEMS_ARCHIVE_AGE if min_age is None else float(min_age)
    now = time.time() if now is None else float(now)
    moved = 0
    with lock():
        for p in ITEMS.glob("*.json"):
            try:
                if now - p.stat().st_mtime < min_age:
                    continue
            except OSError:
                continue
            item = load(p)
            if not item or item.get("state") == "open":
                continue
            items_archive_dir().mkdir(parents=True, exist_ok=True)
            try:
                os.replace(p, items_archive_dir() / p.name)
                moved += 1
            except OSError:
                pass
    return moved


def workers():
    return [w for w in (load(p) for p in WORKERS.glob("*.json")) if w]


def watched():
    """The workers the router has to watch: a live window that holds work, or is starting, waiting, or blocked."""
    live = [w for w in workers() if w.get("state") in WATCHED_STATES
            or (w.get("window_work") and w.get("state") != "closed")]  # work typed in its window
    held = {str(t["task"]): t.get("title", "") for t in agy_tasks()}  # agy tasks the router runs itself
    return live + ([{"name": "agy", "state": "running", "open_tasks": held}] if held else [])


def watch_alive(max_age=15):
    """True while `routerctl watch` is running: it touches WATCHING every cycle. A watch started before this
    version only rewrites CURSOR each cycle, so that counts too."""
    for mark in (WATCHING, CURSOR):
        try:
            if time.time() - mark.stat().st_mtime < max_age:
                return True
        except OSError:
            pass
    return False


def model_words(w):
    """`opus, effort high`: the model and effort level a worker window was started on."""
    return f"{w.get('model') or 'default model'}, effort {w.get('effort') or 'default'}"


TITLE_PREFIX = re.compile(r"^operator(?:'s)?\s+(?:words|asks|asked|request)\s*(?:\([^)]*\))?\s*:\s*", re.I)


def task_title(text):
    """What a task is for, in plain words: its first line, without an "Operator's words:" lead-in or quotes."""
    for line in text.splitlines():
        line = TITLE_PREFIX.sub("", line.strip()).strip().strip('"“”').strip()
        if line:
            return line[:100]
    return ""


def worker_title(w):
    """The title of the worker's current task. Older records have none, so read it from the spawn prompt."""
    if w.get("title"):
        return w["title"]
    prompt = PROMPTS / f"{w.get('name', '')}.md"
    if w.get("task") and prompt.exists():
        m = re.search(r"^TASK (\d+)\nAUTOMATION[^\n]*\n\n(.*)", read(prompt), re.S | re.M)
        if m and int(m.group(1)) == w["task"]:
            return task_title(m.group(2))
    return ""


def open_tasks(w):
    """The worker's open tasks, {number: title}, oldest first. A worker takes a new task at once, even while busy,
    so it can hold several. Older records have only `task`."""
    if "open_tasks" in w:
        return {int(k): v for k, v in w["open_tasks"].items()}
    if w.get("task") and w.get("state") not in ("done", "closed"):
        return {w["task"]: worker_title(w)}
    return {}


def finish_task(worker, task):
    """Take a finished task off the worker's open tasks. The latest task still open becomes its current task.
    Returns the tasks still open."""
    with lock():
        path = WORKERS / f"{worker}.json"
        rec = load(path) or {"name": worker}
        left = open_tasks(rec)
        left.pop(task, None)
        rec["open_tasks"] = {str(k): v for k, v in left.items()}
        if left:
            rec["task"], rec["title"] = list(left.items())[-1]
        save(path, rec)
    return left


def tasks_words(tasks):
    return ", ".join(task_ref(t, title) for t, title in tasks.items())


def task_ref(task, title):
    """`task 7 (what it is for)`. A task number is never shown without its title when the title is known."""
    return f"task {task} ({title})" if title else f"task {task}"


def task_label(item):
    """`Task 7: <what it is for>`, from the item's own snapshot first. Never the worker's latest status."""
    w = load(WORKERS / f"{item['worker']}.json") or {}
    task = item.get("task") or w.get("task")
    title = item.get("title") or (worker_title(w) if task and w.get("task") == task else "")
    if not task:
        return ""
    return f"Task {task}: {title}" if title else f"Task {task}"


def add_item(worker, kind, text, options="", default="", wake=True, task=None, **extra):
    w = load(WORKERS / f"{worker}.json") or {}
    task = task or w.get("task")
    title = open_tasks(w).get(task) or (worker_title(w) if task == w.get("task") else "")
    with lock():
        item = {"id": next_id("next_item"), "worker": worker, "kind": kind, "text": text, "options": options,
                "default": default, "state": "open", "created": time.time(), "alerted": False,
                "texted": False, "escalated": False, "note": "", "task": task, "title": title, **extra}
        save(ITEMS / f"{item['id']}.json", item)
        if wake:
            emit("ITEM", item)
    return item


def update_item(item_id, **changes):
    with lock():
        path = item_file(item_id)
        item = load(path)
        if not item:
            sys.exit(f"no item {item_id}")
        item.update(changes)
        if item.get("state") == "open" and path.parent == items_archive_dir():  # reopened: back where items() looks
            save(ITEMS / path.name, item)
            path.unlink(missing_ok=True)
        else:
            save(path, item)
    return item


def update_worker(name, **changes):
    with lock():
        path = WORKERS / f"{name}.json"
        rec = load(path) or {"name": name}
        rec.update(changes)
        save(path, rec)
    return rec


def run(*args, timeout=10):
    try:
        r = subprocess.run(args, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
        return r.returncode, r.stdout
    except (OSError, subprocess.SubprocessError):
        return 1, ""


def slug(name):
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "project"


def worker_project(name):
    return (load(WORKERS / f"{name}.json") or {}).get("project", name)


_TRUST_CACHE = {}  # (settings path) -> ((mtime_ns, size), trusted set); doctor/drift asked 75 times per check


def _agy_trusted_set():
    """agy's trustedWorkspaces as a normalized set, re-read only when settings.json changes. None if unreadable."""
    try:
        st = AGY_SETTINGS.stat()
        sig = (st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    hit = _TRUST_CACHE.get(str(AGY_SETTINGS))
    if hit and hit[0] == sig:
        return hit[1]
    try:
        known = (json.loads(read(AGY_SETTINGS)) or {}).get("trustedWorkspaces", [])
    except (OSError, ValueError):
        return None
    tset = {os.path.normcase(os.path.realpath(os.path.abspath(str(Path(x).expanduser())))) for x in known if x}
    _TRUST_CACHE[str(AGY_SETTINGS)] = (sig, tset)
    return tset


def trusted(path, conf=None):
    """Workspace trust lookup. Under agy: trustedWorkspaces in agy's settings.json. Under claude: ~/.claude.json."""
    if engine_name(conf) == "agy":
        trusted_set = _agy_trusted_set()
        if trusted_set is None:
            return None
        s = os.path.normcase(os.path.realpath(os.path.abspath(str(Path(path).expanduser()))))
        while True:
            if s in trusted_set:
                return True
            parent = os.path.dirname(s)
            if parent == s:
                return False
            s = parent
    try:
        known = json.loads(read(CLAUDE_JSON)).get("projects", {})
    except (OSError, ValueError):
        return None
    code, out = run("git", "-C", str(path), "rev-parse", "--show-toplevel")
    root = out.strip() if code == 0 and out.strip() else None
    s = os.path.abspath(str(path))
    while True:
        if root and s != root and not s.startswith(root.rstrip("/") + "/"):
            return False
        if known.get(s, {}).get("hasTrustDialogAccepted"):
            return True
        parent = os.path.dirname(s)
        if s == root or parent == s:
            return False
        s = parent


def _canonical_path(path):
    """Canonical path on disk: resolves symlinks and macOS APFS on-disk casing (including nearest existing ancestor)."""
    raw = Path(path).expanduser()
    rp = os.path.realpath(os.path.abspath(str(raw)))
    if fcntl and hasattr(fcntl, "F_GETPATH"):
        cur, tail = Path(rp), []
        while not cur.exists() and cur != cur.parent:
            tail.append(cur.name)
            cur = cur.parent
        if cur.exists():
            try:
                fd = os.open(str(cur), os.O_RDONLY)
                try:
                    buf = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)
                    got = buf.split(b"\0", 1)[0].decode("utf-8", errors="surrogateescape")
                    if got:
                        res = Path(got)
                        for part in reversed(tail):
                            res = res / part
                        return str(res)
                finally:
                    os.close(fd)
            except OSError:
                pass
    return rp


def _path_under_root(path, root):
    """True when canonical path equals or lies inside canonical root (symlink-safe, case-aware)."""
    if not path or not root:
        return False
    p = os.path.normcase(_canonical_path(path))
    r = os.path.normcase(_canonical_path(root))
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def _atomic_json_write(target, data, indent=2):
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    write(tmp, json.dumps(data, indent=indent) + "\n")
    _replace_atomic(tmp, target)


def ensure_trusted_under_root(paths, conf=None, allow_missing=False):
    """atomically trust path(s) in agy settings.json and ~/.claude.json, strictly scoped inside projects_root.
    Never auto-trusts any path resolving outside projects_root. Returns canonical paths newly added to either store."""
    try:
        c = conf if conf is not None else (load(CONFIG, {}) or {})
    except (OSError, ValueError):
        c = {}
    if c.get("auto_trust_projects_root", True) is False:
        return []
    root = c.get("projects_root")
    if not root:
        return []
    items_in = [paths] if isinstance(paths, (str, Path)) else list(paths or [])
    targets, seen = [], set()
    for item in items_in:
        if not item:
            continue
        canon = _canonical_path(item)
        if canon in seen:
            continue
        if not allow_missing and not os.path.isdir(canon):
            continue
        if not _path_under_root(canon, root):
            continue
        seen.add(canon)
        targets.append(canon)
    if not targets:
        return []
    STATE.mkdir(parents=True, exist_ok=True)
    added = set()
    with open(STATE / ".trust.lock", "a+") as lf:
        acquire(lf)
        try:
            # 1. Antigravity CLI (~/.gemini/antigravity-cli/settings.json -> trustedWorkspaces)
            if not (QUIET and not os.environ.get("ROUTER_AGY_SETTINGS")):
                agy_data = None
                if AGY_SETTINGS.exists():
                    try:
                        parsed = json.loads(read(AGY_SETTINGS))
                        if isinstance(parsed, dict):
                            agy_data = parsed
                    except (OSError, ValueError):
                        agy_data = None
                elif os.environ.get("ROUTER_AGY_SETTINGS") or AGY_SETTINGS.parent.is_dir():
                    agy_data = {}
                if agy_data is not None:
                    tw = agy_data.get("trustedWorkspaces")
                    if tw is None:
                        tw = []
                    if isinstance(tw, list):
                        existing = set(tw)
                        new_agy = [p for p in targets if p not in existing]
                        if new_agy:
                            agy_data["trustedWorkspaces"] = tw + new_agy
                            _atomic_json_write(AGY_SETTINGS, agy_data, indent=2)
                            added.update(new_agy)
            # 2. Claude Code (~/.claude.json -> projects.<path>.hasTrustDialogAccepted)
            if not (QUIET and not os.environ.get("ROUTER_CLAUDE_JSON")):
                cj_data = None
                if CLAUDE_JSON.exists():
                    try:
                        parsed = json.loads(read(CLAUDE_JSON))
                        if isinstance(parsed, dict):
                            cj_data = parsed
                    except (OSError, ValueError):
                        cj_data = None
                elif os.environ.get("ROUTER_CLAUDE_JSON") or CLAUDE_JSON.parent.is_dir():
                    cj_data = {}
                if cj_data is not None:
                    projs = cj_data.get("projects")
                    if projs is None:
                        projs = {}
                        cj_data["projects"] = projs
                    if isinstance(projs, dict):
                        changed_cj = False
                        for p in targets:
                            entry = projs.get(p)
                            if not (isinstance(entry, dict) and entry.get("hasTrustDialogAccepted") is True):
                                entry = dict(entry) if isinstance(entry, dict) else {}
                                entry["hasTrustDialogAccepted"] = True
                                projs[p] = entry
                                changed_cj = True
                                added.add(p)
                        if changed_cj:
                            _atomic_json_write(CLAUDE_JSON, cj_data, indent=2)
        finally:
            release(lf)
    return [p for p in targets if p in added]


def auto_trust_projects_root(conf=None):
    """Discover projects_root, all top-level folders, and immediate project worktrees under it, and auto-trust them."""
    try:
        c = conf if conf is not None else (load(CONFIG, {}) or {})
    except (OSError, ValueError):
        return []
    if c.get("auto_trust_projects_root", True) is False:
        return []
    root_str = c.get("projects_root")
    if not root_str:
        return []
    root = Path(root_str).expanduser()
    if not root.is_dir():
        return []
    candidates = [root]
    try:
        top_entries = sorted(root.iterdir())
    except OSError:
        return []
    for p in top_entries:
        if p.name.startswith(".") or not p.is_dir():
            continue
        candidates.append(p)
        for wt_parent in (p / ".worktrees", p / ".claude" / "worktrees"):
            if wt_parent.is_dir():
                try:
                    for wt in sorted(wt_parent.iterdir()):
                        if wt.is_dir():
                            candidates.append(wt)
                except OSError:
                    pass
    return ensure_trusted_under_root(candidates, conf=c)


# presence ---------------------------------------------------------------------

def idle_seconds():
    code, out = run("ioreg", "-c", "IOHIDSystem")
    m = re.search(r'"HIDIdleTime"\s*=\s*(\d+)', out) if code == 0 else None
    return int(m.group(1)) // 1_000_000_000 if m else None


def screen_locked():
    code, out = run("ioreg", "-n", "Root", "-d1", "-a")
    return code == 0 and re.search(r"CGSSessionScreenIsLocked</key>\s*<true/>", out) is not None


def is_away():
    forced = read(OVERRIDE).strip() if OVERRIDE.exists() else "auto"
    if forced in ("on", "off"):
        return forced == "on", f"override {forced}"
    if screen_locked():
        return True, "screen locked"
    idle = idle_seconds()
    if idle is None:
        return True, "idle time unavailable"
    return idle >= cfg()["away_idle_seconds"], f"idle {idle}s"


# desktop and text actions -----------------------------------------------------

def notify(title, body, subtitle=""):
    if QUIET:
        return
    script = ['-e', 'on run argv', '-e', 'display notification (item 2 of argv) with title (item 1 of argv) '
              'subtitle (item 3 of argv) sound name "Glass"', '-e', 'end run']
    run("osascript", *script, title, body, subtitle)


def raise_router():
    if QUIET or not cfg().get("focus_router", False):  # off unless the operator turns it on: it takes their focus
        return
    run("open", "-a", cfg()["router_terminal"])


def telegram_token():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    env = Path.home() / ".claude" / "channels" / "telegram" / ".env"
    if not token and env.exists():
        m = re.search(r"^TELEGRAM_BOT_TOKEN=(.+)$", read(env), re.M)
        token = m.group(1).strip() if m else ""
    return token


def telegram_setup_guide(has_token=False, has_chat=False):
    """Step-by-step Windows/cross-OS Telegram setup guide (works natively without Claude plugins or Bun)."""
    env_path = Path.home() / ".claude" / "channels" / "telegram" / ".env"
    rc_cmd = "./bin/routerctl"
    lines = ["Telegram setup guide (native Python Bot API — no plugin or Bun needed under agy):"]
    if not has_token:
        lines += [
            "  1. Open Telegram, message @BotFather, send /newbot, and copy the bot token.",
            f"  2. Run `{rc_cmd} setup` (choose channel `telegram`) or save `TELEGRAM_BOT_TOKEN=<token>` in {env_path}.",
        ]
    if not has_chat:
        step = "3" if not has_token else "1"
        lines.append(
            f"  {step}. Send one message to your bot in Telegram while the router daemon runs so it learns your chat ID "
            f"automatically (or run `{rc_cmd} set-chat <chat_id>`)."
        )
    step = ("4" if not has_token else "2") if not has_chat else ("3" if not has_token else "1")
    lines.append(f"  {step}. Turn texts on with `{rc_cmd} texts --set on` and verify with `{rc_cmd} doctor`.")
    return "\n".join(lines)


def texts_on(conf=None):
    """one switch for every text to the operator (`routerctl texts --set on|off`, `texts` in router.json).
    Off: no item, escalation, backstop, DONE or confirmation text goes out; desktop alerts and the tabs stay.
    `text_channel: none` also keeps texting off."""
    c = conf or cfg()
    return c.get("text_channel", "imessage") != "none" and c.get("texts", True) is not False


def record_sent_text(text):
    """Remember outbound texts briefly so the iMessage self-chat poller never treats our own sends as inbound."""
    norm = " ".join(str(text or "").split())
    if not norm:
        return
    now = time.time()
    with lock():
        kept = [x for x in (load(SENT_TEXTS, []) or []) if isinstance(x, dict) and now - x.get("t", 0) < 180]
        kept.append({"t": now, "norm": norm})
        save(SENT_TEXTS, kept[-100:])


def is_sent_echo(text):
    norm = " ".join(str(text or "").split())
    if not norm:
        return True
    now = time.time()
    kept = [x for x in (load(SENT_TEXTS, []) or []) if isinstance(x, dict) and now - x.get("t", 0) < 180]
    return any(x.get("norm") == norm for x in kept)


def send_text(text):
    """Text the operator. ROUTER_TEXT_STUB (selftest) appends the text to that file instead: nothing leaves the Mac."""
    if not texts_on():
        return False
    stub = os.environ.get("ROUTER_TEXT_STUB")
    if stub:
        with open(stub, "a", encoding="utf-8") as f:
            f.write(text + "\n")
        record_sent_text(text)
        return True
    chat = read(CHAT).strip() if CHAT.exists() and not QUIET else ""
    if not chat:
        return False
    if cfg()["text_channel"] == "imessage":
        script = ['-e', 'on run argv', '-e',
                  'tell application "Messages" to send (item 1 of argv) to chat id (item 2 of argv)', '-e', 'end run']
        ok = run("osascript", *script, text, chat)[0] == 0
        if ok:
            record_sent_text(text)
        return ok
    token = telegram_token()
    if not token:
        return False
    data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
    try:
        urllib.request.urlopen(f"https://api.telegram.org/bot{token}/sendMessage", data, timeout=15)
        record_sent_text(text)
        return True
    except OSError:
        return False


def cmd_reply(a):
    """Send a text to the operator over the configured text_channel (imessage or telegram). Respects `texts` switch."""
    text = " ".join(a.text) if a.text else (sys.stdin.read() if not sys.stdin.isatty() else "")
    text = text.strip()
    if not text:
        sys.exit("reply needs message text as an argument or on stdin")
    if not texts_on():
        print("TEXTS OFF: texts to the operator are switched off (routerctl texts). Nothing was sent.")
        return
    if not send_text(text):
        sys.exit("FAILED to send text (check operator_chat, Messages/Telegram config, and Full Disk Access).")
    print("SENT")


def extract_attributed_body(blob):
    """Extract UTF-8 message text from macOS Messages attributedBody NSTypedStream bytes when `text` column is NULL."""
    if not blob:
        return ""
    data = bytes(blob)
    idx = data.find(b"NSString")
    if idx < 0:
        return ""
    pos = data.find(b"+", idx + 8)
    if pos < 0 or pos + 1 >= len(data):
        return ""
    pos += 1
    first = data[pos]
    if first < 0x80:
        length, start = first, pos + 1
    elif first == 0x81 and pos + 3 <= len(data):
        length, start = int.from_bytes(data[pos + 1:pos + 3], "little"), pos + 3
    elif first == 0x82 and pos + 5 <= len(data):
        length, start = int.from_bytes(data[pos + 1:pos + 5], "little"), pos + 5
    else:
        return ""
    return data[start:start + length].decode("utf-8", errors="replace").strip()


def poll_imessage(conf):
    """Read new inbound iMessages from operator_chat in chat.db and emit INBOUND events (agy engine)."""
    db_path = Path(os.environ.get("ROUTER_IMESSAGE_DB") or Path.home() / "Library" / "Messages" / "chat.db")
    chat = read(CHAT).strip() if CHAT.exists() else ""
    if not chat or not db_path.exists():
        return
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
    except sqlite3.Error:
        return
    try:
        cur = con.cursor()
        if not IMESSAGE_ROWID.exists():
            row = cur.execute("SELECT COALESCE(MAX(ROWID), 0) FROM message").fetchone()
            write(IMESSAGE_ROWID, str(row[0] if row else 0))
            return
        last_id = int(read(IMESSAGE_ROWID).strip() or "0")
        ident = chat.split(";")[-1] if ";" in chat else chat
        rows = cur.execute(
            "SELECT m.ROWID, m.text, m.attributedBody, COALESCE(m.associated_message_type, 0) "
            "FROM message m "
            "JOIN chat_message_join cmj ON cmj.message_id = m.ROWID "
            "JOIN chat c ON c.ROWID = cmj.chat_id "
            "WHERE m.ROWID > ? AND (c.guid = ? OR c.chat_identifier = ?) "
            "ORDER BY m.ROWID ASC LIMIT 50",
            (last_id, chat, ident),
        ).fetchall()
        max_seen = last_id
        for rowid, text, body, assoc in rows:
            max_seen = max(max_seen, int(rowid))
            if assoc:  # tapbacks / reactions
                continue
            msg = (text or "").strip() or extract_attributed_body(body)
            if not msg or msg.startswith("ROUTER-BACKSTOP") or is_sent_echo(msg):
                continue
            with lock():
                emit("INBOUND", {"id": int(rowid), "worker": "operator", "kind": "IMESSAGE"}, msg[:2000])
            daemon_log(f"inbound imessage #{rowid}: {clip(msg, 120)}")
        if max_seen > last_id:
            write(IMESSAGE_ROWID, str(max_seen))
    except sqlite3.Error as exc:
        daemon_log(f"imessage poll failed: {exc}")
    finally:
        con.close()


def poll_telegram(conf):
    """Poll Telegram Bot API getUpdates for operator messages and emit INBOUND events (agy engine)."""
    token = telegram_token()
    if not token:
        return
    base = os.environ.get("ROUTER_TELEGRAM_API") or f"https://api.telegram.org/bot{token}"
    offset = int(read(TELEGRAM_OFFSET).strip() or "0") if TELEGRAM_OFFSET.exists() else 0
    url = f"{base}/getUpdates?timeout=0" + (f"&offset={offset}" if offset else "")
    try:
        with urllib.request.urlopen(url, timeout=10) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except (OSError, ValueError):
        return
    chat = read(CHAT).strip() if CHAT.exists() else ""
    next_off = offset
    for upd in payload.get("result") or []:
        uid = int(upd.get("update_id") or 0)
        next_off = max(next_off, uid + 1)
        m = upd.get("message") or {}
        cid = str((m.get("chat") or {}).get("id") or "")
        text = str(m.get("text") or "").strip()
        if not cid or not text:
            continue
        if not chat:
            write(CHAT, cid)
            chat = cid
        if cid != chat:
            continue
        with lock():
            emit("INBOUND", {"id": uid, "worker": "operator", "kind": "TELEGRAM"}, text[:2000])
        daemon_log(f"inbound telegram #{uid}: {clip(text, 120)}")
    if next_off > offset:
        write(TELEGRAM_OFFSET, str(next_off))


def poll_inbound(conf):
    if engine_name(conf) != "agy":
        return
    if not texts_on(conf):
        return
    if QUIET and not (os.environ.get("ROUTER_IMESSAGE_DB") or os.environ.get("ROUTER_TELEGRAM_API")):
        return
    if conf.get("text_channel") == "imessage":
        poll_imessage(conf)
    elif conf.get("text_channel") == "telegram":
        poll_telegram(conf)


def clock(t):
    return est(t, "%-I:%M %p %Z")


def backstop_text(due, now):
    """Fixed text only. An iMessage self-chat send has no echo filter here, so it returns to the router as inbound.
    One item: what it is. Several: one short summary, never a text per item."""
    def times(i):
        return f", {i['count']} failures" if i.get("count", 1) > 1 else ""
    if len(due) == 1:
        item = due[0]
        if item.get("resets_at", 0) > now:
            who = "the router's turns are" if item["worker"] == "router" else f"{item['worker']} is"
            return (f"ROUTER-BACKSTOP: {who} failing on the Claude usage limit (item {item['id']}{times(item)}). "
                    f"It resets {clock(item['resets_at'])}. No other text about it before then"
                    + ("; one text when the router is back." if item["worker"] == "router" else "."))
        minutes = int((now - item["created"]) / 60)
        return (f"ROUTER-BACKSTOP: item {item['id']} from {item['worker']} ({item['kind']}{times(item)}) has waited "
                f"{minutes} minutes and the router is not responding. Check the router window on the Mac.")
    listed = "; ".join(f"#{i['id']} {i['worker']} {i['kind']}" + (f" x{i['count']}" if i.get("count", 1) > 1 else "")
                       + (f", limit resets {clock(i['resets_at'])}" if i.get("resets_at") else "") for i in due[:5])
    more = f"; and {len(due) - 5} more" if len(due) > 5 else ""
    return (f"ROUTER-BACKSTOP: {len(due)} items are waiting and the router is not responding: {listed}{more}. "
            f"Check the router window on the Mac.")


def flush_backstops(due, now, conf):
    """send what is due as at most one text per backstop_gap_seconds. An item for a usage limit whose
    reset time was already texted is covered by that text until the reset. A `back` text, owed after a texted
    router failure closed by itself, goes out first."""
    gap = float(conf.get("backstop_gap_seconds", BACKSTOP_GAP))
    with lock():
        st = load(BACKSTOP, {}) or {}
    limits, send = st.get("limits", {}), []
    for item in due:
        until = limits.get(item.get("cause") or "", 0)
        if item.get("resets_at") and now < until and item["resets_at"] <= until + 60:
            update_item(item["id"], texted=True, texted_by="covered",
                        note=f"covered by the usage-limit text already sent; the limit resets {clock(until)}")
            daemon_log(f"backstop text for item {item['id']} ({item['worker']} {item['kind']}): not sent; the "
                       f"usage-limit text already sent covers it until {clock(until)}")
            continue
        send.append(item)
    if not (send or st.get("back")):
        return
    if now - st.get("last_sent", 0) < gap:
        for item in send:
            if not item.get("backstop_capped"):
                update_item(item["id"], backstop_capped=True)
                daemon_log(f"backstop text for item {item['id']} ({item['worker']} {item['kind']}): held; a text went "
                           f"out at {clock(st['last_sent'])} and at most one goes out every {int(gap // 60)} minutes")
        return
    if st.get("back"):
        n = st.get("back_failures", 0)
        text = ("ROUTER-BACKSTOP: the router is back; its turns work again"
                + (f" after {n} failed turns." if n > 1 else ".") + " Nothing to do.")
        if send_text(text):
            daemon_log(f"back text for item{'s' * (len(st['back']) > 1)} {', '.join(map(str, st['back']))}: sent")
            with lock():
                st = load(BACKSTOP, {}) or {}
                st.update(last_sent=now, back=[], back_failures=0)
                save(BACKSTOP, st)
        return  # the items due wait for the next gap
    if send_text(backstop_text(send, now)):
        with lock():
            st = load(BACKSTOP, {}) or {}
            st["last_sent"] = now
            for item in send:
                if item.get("resets_at", 0) > now:
                    st.setdefault("limits", {})[item.get("cause") or ""] = max(
                        item["resets_at"], st.get("limits", {}).get(item.get("cause") or "", 0))
            save(BACKSTOP, st)
        for item in send:
            update_item(item["id"], texted=True, note="backstop sent")
            daemon_log(f"backstop text for item {item['id']} ({item['worker']} {item['kind']}): sent"
                       + (f", one text for {len(send)} items" if len(send) > 1 else ""))
        return
    for item in send:
        if not item.get("backstop_tried"):
            update_item(item["id"], backstop_tried=True)
            daemon_log(f"backstop text for item {item['id']} ({item['worker']} {item['kind']}): not sent "
                       f"(no chat id saved, or the send failed); trying again each cycle")


# setup and start --------------------------------------------------------------

def ask(label, default, choices=None):
    while True:
        answer = input(f"{label} [{default}]: ").strip() or default
        if not choices or answer in choices:
            return answer
        print(f"Choose one of: {', '.join(choices)}")


def write_settings(conf):
    py = str(Path(sys.executable).resolve())
    script = str(Path(__file__).resolve())

    def hook(kind, matcher=None, background=False):
        entry = {"type": "command", "command": py, "args": [script, "hook", kind]}
        if background:
            entry["async"] = True
        block = {"hooks": [entry]}
        if matcher:
            block["matcher"] = matcher
        return block

    save(HOME / "config" / "worker-settings.json", {
        "crossSessionInbound": "accept",
        "enabledPlugins": {PLUGIN.format("imessage"): False, PLUGIN.format("telegram"): False},
        "permissions": {"deny": ["AskUserQuestion", "EnterPlanMode"]},
        "autoMode": {"allow": ["$defaults"]},
        "hooks": {
            "SessionStart": [hook("start", "startup")],
            # a call that opens a sign-in waits until the worker has run `signin` (bin/signin_hook.py)
            "PreToolUse": [{"matcher": "Bash|PowerShell|mcp__firefox__open_tab|mcp__firefox__navigate|"
                                       "mcp__claude-in-chrome__navigate|mcp__claude-in-chrome__tabs_create_mcp",
                            "hooks": [{"type": "command", "command": py,
                                       "args": ["-I", "-S", str(Path(script).with_name("signin_hook.py"))]}]}],
            "Notification": [hook("permission", "permission_prompt"), hook("elicitation", "elicitation_dialog"),
                             hook("url", "elicitation_url_dialog"), hook("idle", "idle_prompt")],
            "PostToolUse": [hook("reported", "SendMessage"), hook("clear", background=True),
                            {"hooks": [{"type": "command", "command": py,  # fast, stdlib only, no routerctl
                                        "args": ["-I", "-S", str(Path(script).with_name("typed_hook.py"))]}]}],
            "Stop": [hook("stop")],
            "StopFailure": [hook("failure")],
            "SessionEnd": [hook("end")],
        },
    })
    save(HOME / "config" / "router-session.json", {"crossSessionInbound": "accept",
                                                   "hooks": {"StopFailure": [hook("router-failure")],
                                                             "Stop": [hook("router-stop")]}})
    entry = Path(script).with_name("_rc.py")
    entry_str = str(entry) if entry.is_file() else script
    agy_allow = [
        "command(./bin/routerctl)",
        f"command({py} {script})",
        f"command({py} {entry_str})",
    ]
    sl_script = Path(script).with_name("agy_statusline.py")
    agy_router_cfg = {
        "agentMode": "accept-edits",
        "toolPermission": "always-proceed",
        "allowNonWorkspaceAccess": True,
        "permissions": {
            "allow": agy_allow,
            "deny": [
                "write_file(*)",
                "read_url(*)",
                "execute_url(*)",
                "mcp(*)",
            ],
        },
    }
    if sl_script.is_file():
        agy_router_cfg["statusLine"] = {
            "type": "command",
            "command": f"{quote_arg(py)} -X utf8 {quote_arg(sl_script)}",
        }
    save(HOME / "config" / "agy-router-settings.json", agy_router_cfg)
    (HOME / ".agents").mkdir(exist_ok=True)
    save(HOME / ".agents" / "hooks.json", {
        "router-stop": {
            "Stop": [
                {
                    "type": "command",
                    "command": f"{quote_arg(py)} {quote_arg(entry_str)} hook agy-router-stop",
                    "timeout": 15,
                }
            ]
        }
    })
    channel = conf["text_channel"]
    allow = ["Bash(./bin/routerctl *)", "ListAgents", "SendMessage", "Monitor"]
    if channel != "none":
        allow.append(f"mcp__plugin_{channel}_{channel}__reply")
    (HOME / ".claude").mkdir(exist_ok=True)
    project = load(HOME / ".claude" / "settings.json", {})
    project["permissions"] = {"allow": allow, "deny": ["AskUserQuestion", "Edit", "Write", "NotebookEdit"]}
    save(HOME / ".claude" / "settings.json", project)
    sh = HOME / "bin" / "routerctl"
    # run through bin/_rc.py, which imports routerctl from cached bytecode (3-5x faster start).
    write(sh, f'#!/bin/sh\nexec "{py}" "{entry_str}" "$@"\n')
    sh.chmod(0o755)


def install_plugin(channel):
    claude = shutil.which("claude")
    steps = [["plugin", "marketplace", "add", "anthropics/claude-plugins-official"],
             ["plugin", "install", PLUGIN.format(channel), "--scope", "project"]]
    for step in steps:
        ok = bool(claude) and subprocess.run([claude, *step], cwd=HOME).returncode == 0
        if not ok and step[1] == "install":
            print(f"Run this in {HOME}: claude {' '.join(step)}")


def cmd_setup(a):
    old = load(CONFIG, {})
    prompt = not a.yes
    root = a.root or old.get("projects_root") or "~/projects"
    while True:
        root = ask("Projects root folder", root) if prompt else root
        path = Path(root).expanduser()
        if path.is_dir():
            break
        if not prompt:
            sys.exit(f"not a folder: {path}")
        print(f"Not a folder: {path}")
    level = a.automation or old.get("automation") or "auto"
    level = ask("Automation level, manual | edits | auto | full", level, LEVELS) if prompt else level
    if level == "full" and old.get("automation") != "full" and not sys.stdin.isatty():
        sys.exit("full can only be set in a real terminal")
    default_channel = a.channel or old.get("text_channel") or "imessage"
    choices = ["imessage", "telegram", "none"]
    channel = ask(f"Text channel, {' | '.join(choices)}", default_channel, choices) if prompt else default_channel
    if channel not in choices:
        sys.exit(f"{channel} is not available on this OS")
    eng = getattr(a, "engine", None) or old.get("engine") or DEFAULT_ENGINE
    conf = {"engine": eng, "router_terminal": "iTerm" if channel == "imessage" else "Terminal",
            "worker_terminal": default_worker_terminal(),
            "router_model": "gemini-4-neon-high" if eng == "agy" else "opus", "worker_model": "", "max_workers": 6,
            "away_idle_seconds": 300, "ack_seconds": 600, "backstop_seconds": 120, "backstop_gap_seconds": BACKSTOP_GAP,
            "startup_grace_seconds": 60, "focus_router": False, "text_max_chars": 300, "start_at_login": True,
            "project_overrides": {}, "agy_share": AGY_SHARE, "agy_models": AGY_MODELS, **SELF_HEAL_DEFAULTS}
    conf.update(old)
    if getattr(a, "engine", None):
        conf["engine"] = a.engine
    if conf["engine"] == "agy" and conf.get("router_model") in ("", "opus", "sonnet"):
        conf["router_model"] = "gemini-4-neon-high"
    elif conf["engine"] == "claude" and conf["router_model"] == "sonnet":
        conf["router_model"] = "opus"
    if conf["ack_seconds"] == 300:  # the old 5-minute default; an item is texted after 10 minutes unanswered
        conf["ack_seconds"] = 600
    if conf.get("self_heal_recurrence_threshold") == 1:  # the old first-hit default; low-severity waits for 3
        conf["self_heal_recurrence_threshold"] = SELF_HEAL_DEFAULTS["self_heal_recurrence_threshold"]
    conf.update(projects_root=str(path), automation=level, text_channel=channel)
    if prompt:
        login = ask("Start the router at login, y | n", "y" if conf["start_at_login"] else "n", ["y", "n"])
        conf["start_at_login"] = login == "y"
    if prompt:
        conf["router_terminal"] = ask("Router terminal app", conf["router_terminal"])
        conf["worker_terminal"] = ask("Worker terminal app", conf["worker_terminal"])
    save(CONFIG, conf)
    write_settings(conf)
    if channel == "telegram" and not telegram_token():
        if prompt:
            print(telegram_setup_guide(has_token=False, has_chat=CHAT.exists()))
            token = getpass.getpass("Telegram bot token from BotFather (hidden; Enter to configure later): ").strip()
            if token:
                env = Path.home() / ".claude" / "channels" / "telegram"
                env.mkdir(parents=True, exist_ok=True)
                write(env / ".env", f"TELEGRAM_BOT_TOKEN={token}\n", mode=0o600)
            else:
                print("Skipped saving a Telegram token for now. Add it anytime and re-run doctor.")
        else:
            print(telegram_setup_guide(has_token=False, has_chat=CHAT.exists()))
    if conf["engine"] == "claude" and channel != "none":
        install_plugin(channel)
    clear_download_tag()
    if conf.get("worker_terminal", "").startswith("iTerm") and app_installed("iTerm"):
        ensure_iterm_worker_profiles()
    print(set_login_item(conf["start_at_login"], conf))
    print(set_router_command())
    cmd_scan(a, compact=not prompt)
    print(f"Setup complete. Engine: {conf['engine']}. Automation: {level}. Text channel: {channel}.")
    doctor(cfg())


def clear_download_tag():
    """Files saved by a browser or the Claude app carry a macOS download tag, and Gatekeeper then refuses the starter."""
    starter = HOME / "start-router.command"
    if starter.exists() and "com.apple.quarantine" in run("xattr", str(starter))[1]:
        run("xattr", "-d", "com.apple.quarantine", str(starter))
        print("Removed the macOS download tag from start-router.command.")


def _in_temp(path):
    """True when path is inside the OS temp directory or a router-selftest scratch folder."""
    try:
        p = Path(path).resolve()
        t = Path(tempfile.gettempdir()).resolve()
        return p == t or t in p.parents or any(part.startswith("router-selftest-") for part in p.parts)
    except OSError:
        return False


def _skip_real_home_install():
    """Never overwrite or delete the operator's real launcher or login item from a selftest or temp copy."""
    return (QUIET or _in_temp(HOME)) and not _in_temp(Path.home())


def login_item_path():
    return Path.home() / "Library" / "LaunchAgents" / "com.agent-router.start.plist"


def set_login_item(on, conf):
    if _skip_real_home_install():
        return "Login item: skipped in test/temp environment."
    path = login_item_path()
    if not on:
        path.unlink(missing_ok=True)
        return "Login item: off."
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        plistlib.dump({"Label": "com.agent-router.start", "RunAtLoad": True,
                       "ProgramArguments": ["/usr/bin/open", "-a", conf["router_terminal"],
                                            str(HOME / "start-router.command")]}, f)
    return f"Login item: on ({path})."


COMMAND_MARK = "# agent-router starter"


def set_router_command():
    """A `router` command on PATH that runs this install's starter, so starting the router is one word."""
    if _skip_real_home_install():
        return "Router command: skipped in test/temp environment."
    path = Path.home() / ".local" / "bin" / "router"
    if path.exists() and COMMAND_MARK not in read(path):
        return f"Router command: {path} already exists and is not ours. Left alone."
    path.parent.mkdir(parents=True, exist_ok=True)
    write(path, f'#!/bin/zsh\n{COMMAND_MARK}\nexec "{HOME / "start-router.command"}" "$@"\n')
    path.chmod(0o755)
    on_path = str(path.parent) in os.environ.get("PATH", "").split(os.pathsep)
    return f"Router command: type router in any terminal ({path})" + ("." if on_path else
                                                                    f". Add {path.parent} to PATH first.")


def cmd_login_item(a):
    conf = cfg()
    if a.state:
        conf["start_at_login"] = a.state == "on"
        save(CONFIG, conf)
        print(set_login_item(conf["start_at_login"], conf))
    else:
        print(f"Login item: {'on' if login_item_path().exists() else 'off'}.")


def cmd_start(a):
    if (HOME / "ROUTER.md").exists():
        # This is the source folder. The router runs from the installed copy, so hand over to its starter.
        dest = Path(read(STATE / "install_path").strip()) if (STATE / "install_path").exists() else HOME.parent / "_router"
        starter = dest / "start-router.command"
        if not starter.exists():
            sys.exit(f"This is the router's source folder. Install it first: python3 bin/routerctl.py install "
                     f"{HOME.parent / '_router'}")
        print(f"This is the source folder. Starting the installed router in {dest}.")
        sys.exit(subprocess.call([str(starter)]))
    in_window = bool(getattr(a, "in_window", False))
    if not CONFIG.exists():
        cmd_setup(argparse.Namespace(root=None, automation=None, channel=None, engine=None, yes=False))
    conf = cfg()
    holder = open(STATE / "router.lock", "a+")  # held until this start exits, so two starts cannot both run
    try:
        acquire(holder, block=False)
    except OSError:
        if not daemon_running():
            log = open(STATE / "daemon.log", "a", encoding="utf-8")
            denv = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
            subprocess.Popen([sys.executable, _rc_entry(), "daemon"], stdin=subprocess.DEVNULL,
                             stdout=log, stderr=log, env=denv, start_new_session=True)
            print("Started a fresh background daemon for the running router.")
        print(f"The router is already running, in {conf['router_terminal']}.")
        return
    want, marker = TERM_PROGRAMS.get(conf["router_terminal"]), STATE / "relaunch"
    recent = marker.exists() and time.time() - marker.stat().st_mtime < 30
    if want and os.environ.get("TERM_PROGRAM") != want and not recent:
        marker.touch()
        holder.close()  # release, so the copy opened in the router terminal can take the lock
        if run("open", "-g", "-a", conf["router_terminal"], str(HOME / "start-router.command"))[0] == 0:
            print(f"Opened the router in {conf['router_terminal']}.")
            return
        holder = open(STATE / "router.lock", "a+")
        try:
            acquire(holder, block=False)
        except OSError:
            print("The router is already running.")
            return
        print(f"Could not open {conf['router_terminal']}. Starting here.")
    if not doctor(conf):
        print("Starting anyway. Fix the FAIL lines above.")
    env = {k: v for k, v in os.environ.items()
           if k not in ("ROUTER_WORKER", "ROUTER_TASK", "ROUTER_RUN_DIR", "ROUTER_AGY_DIRECT",
                        "ROUTER_TASK_STARTED", "AGY_CLI_AUTO_COMPACT_OVERRIDE", "ROUTER_AGY_AUTO_COMPACT_PCT")}
    env.update(CLAUDE_CLIENT_PRESENCE_FILE=str(PRESENT), ROUTER_ROLE="router", ROUTER_HOME=str(HOME),
               ROUTER_CWD=str(HOME), ROUTER_SESSION_STARTED=f"{time.time():.6f}",
               PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    if sys.stdout.isatty():
        sys.stdout.write("\x1b]0;router\x07")
        sys.stdout.flush()
    log = open(STATE / "daemon.log", "a", encoding="utf-8")
    denv = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
    subprocess.Popen([sys.executable, _rc_entry(), "daemon"], stdin=subprocess.DEVNULL,
                     stdout=log, stderr=log, env=denv, start_new_session=True)
    subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())])
    tty = os.ttyname(sys.stdin.fileno()) if sys.stdin.isatty() else ""
    if os.environ.get("TERM_PROGRAM") == "iTerm.app" and tty:
        for sub in ("questions", "results"):  # tabs open left to right: router, Questions, Results
            print(open_tab(tty, os.getpid(), sub))
    if engine_name(conf) == "agy":
        agy_exe = agy_bin()
        if not agy_exe.exists():
            sys.exit(f"agy not found at {agy_exe}")
        settings_path = HOME / "config" / "agy-router-settings.json"
        cur_settings = load(settings_path) if settings_path.exists() else None
        if (not isinstance(cur_settings, dict)
                or not isinstance(cur_settings.get("statusLine"), dict)
                or "agy_statusline.py" not in str(cur_settings["statusLine"].get("command") or "")
                or not (HOME / ".agents" / "hooks.json").exists()):
            write_settings(conf)
        rmodel = router_agy_model(conf)
        env["ROUTER_MODEL"] = rmodel
        _, base_sl = agy_statusline_command()
        if base_sl:
            env["ROUTER_BASE_STATUSLINE"] = base_sl
        else:
            env.pop("ROUTER_BASE_STATUSLINE", None)
        args = [str(agy_exe), "--model", rmodel,
                "--add-dir", str(Path(conf["projects_root"]).expanduser()),
                "--settings", str(settings_path),
                "-i", "Run the STARTUP procedure."]
    else:
        claude = shutil.which("claude")
        if not claude:
            sys.exit("claude is not on PATH")
        args = [claude, "Run the STARTUP procedure.", "--name", "router",
                "--model", conf["router_model"], "--permission-mode", "auto",
                "--settings", str(HOME / "config" / "router-session.json"), "--add-dir", conf["projects_root"]]
        if conf.get("text_channel", "imessage") != "none":
            args += ["--channels", "plugin:" + PLUGIN.format(conf["text_channel"])]
    proc = subprocess.Popen(args, cwd=HOME, env=env)
    write(ROUTER_PID, f"{proc.pid}\n{tty}\n")
    try:
        code = proc.wait()
        sys.exit(code)
    finally:
        ROUTER_PID.unlink(missing_ok=True)
        if (load(ROUTER_WINDOW_FILE) or {}).get("pid") == os.getpid():
            ROUTER_WINDOW_FILE.unlink(missing_ok=True)


def router_proc():
    """(pid, tty) of the running router process (agy or claude), or None."""
    if ROUTER_PID.exists():
        lines = read(ROUTER_PID).splitlines()
        if lines and lines[0].strip().isdigit() and pid_alive(lines[0].strip()):
            return int(lines[0].strip()), (lines[1].strip() if len(lines) > 1 else "")
    return claude_proc("router")


# checks -----------------------------------------------------------------------

def check(ok, name, detail, fix="", level="FAIL"):
    print(f"{'OK' if ok else level} {name}: {detail}" + (f". Fix: {fix}" if fix and not ok else ""))
    return ok or level != "FAIL"


def app_installed(app):
    dirs = ["/Applications", "/Applications/Utilities", "/System/Applications", "/System/Applications/Utilities",
            str(Path.home() / "Applications")]
    names = [app, "iTerm"] if app == "iTerm2" else [app]
    return any(Path(d, f"{n}.app").exists() for d in dirs for n in names if n)


def default_worker_terminal():
    """Default worker/agy terminal on macOS: iTerm (dedicated tabbed workers window) with Terminal fallback."""
    return "iTerm" if app_installed("iTerm") else "Terminal"


def doctor(conf):
    ok = []
    eng = engine_name(conf)
    if eng == "agy":
        agy_exe = agy_bin()
        ver = run(str(agy_exe), "--version")[1].strip() if agy_exe.exists() else ""
        ok.append(check(bool(ver), "agy", f"{ver} ({agy_exe})" if ver else f"not found at {agy_exe}",
                        "install Antigravity CLI (agy)"))
    else:
        claude = shutil.which("claude")
        version = run(claude, "--version")[1].strip() if claude else ""
        m = re.search(r"(\d+)\.(\d+)\.(\d+)", version)
        good = bool(m) and tuple(int(x) for x in m.groups()) >= MIN_CLAUDE
        ok.append(check(good, "claude", version or "not on PATH", "install or update Claude Code to 2.1.236 or later"))
    ok.append(check(sys.version_info >= (3, 8), "python", sys.version.split()[0], "install Python 3.8 or later"))
    if eng == "claude":
        bun = shutil.which("bun")
        ok.append(check(bool(bun), "bun", bun or "not on PATH", "brew install bun"))
    for key in ("router_terminal", "worker_terminal"):
        app = conf.get(key, "")
        ok.append(check(app_installed(app), key, app, f"install {app} or change {key} in config/router.json"))
    tagged = "com.apple.quarantine" in run("xattr", str(HOME / "start-router.command"))[1]
    ok.append(check(not tagged, "starter", "macOS download tag present" if tagged else "no download tag",
                    "./bin/routerctl setup --yes"))
    cmd_path = Path.home() / ".local" / "bin" / "router"
    if (HOME / "start-router.command").exists() and not _in_temp(HOME) and cmd_path.exists():
        cmd_txt = read(cmd_path)
        if COMMAND_MARK in cmd_txt:
            m_exec = re.search(r'exec\s+"([^"]+)"', cmd_txt)
            target = Path(m_exec.group(1)) if m_exec else None
            cmd_ok = bool(target and target.exists() and not _in_temp(target))
            ok.append(check(cmd_ok, "router command",
                            f"{cmd_path} -> {target}" if cmd_ok else f"{cmd_path} points to invalid starter ({target})",
                            "./bin/routerctl setup --yes"))
    if conf.get("text_channel") == "none":
        hint = ""
        ok.append(check(True, "texting", f"off (text_channel none in config/router.json): no texts{hint}"))
    elif conf["text_channel"] == "imessage":
        try:
            with open(Path.home() / "Library" / "Messages" / "chat.db", "rb"):
                readable = True
        except OSError:
            readable = False
        ok.append(check(readable, "full disk access",
                        f"the app running this check {'can' if readable else 'cannot'} read Messages",
                        f"System Settings > Privacy & Security > Full Disk Access > add {conf['router_terminal']}",
                        level="WARN" if eng == "agy" and not texts_on(conf) else "FAIL"))
    else:
        has_tok = bool(telegram_token())
        has_chat = CHAT.exists() and bool(read(CHAT).strip())
        ok.append(check(has_tok, "telegram token", "found" if has_tok else "missing",
                        "message @BotFather -> /newbot, then run `./bin/routerctl setup` (or set TELEGRAM_BOT_TOKEN)"))
        if has_tok:
            ok.append(check(has_chat, "telegram chat", f"paired ({CHAT})" if has_chat else "not paired yet",
                            "message your Telegram bot once while the daemon runs, or run `./bin/routerctl set-chat <chat_id>`",
                            level="WARN"))
    if eng == "agy":
        hooks_path = HOME / ".agents" / "hooks.json"
        hooks_ok = isinstance(load(hooks_path), dict) and "router-stop" in (load(hooks_path) or {})
        ok.append(check(hooks_ok, "agy hooks", str(hooks_path) if hooks_ok else "missing or invalid",
                        "./bin/routerctl setup --yes"))
        ghooks = load(AGY_GLOBAL_HOOKS)
        guard = ghooks.get("router-signin-guard") if isinstance(ghooks, dict) else None
        guard_cmds = [
            h.get("command", "")
            for entry in (guard.get("PreToolUse") or [] if isinstance(guard, dict) else [])
            if isinstance(entry, dict)
            for h in (entry.get("hooks") or [])
            if isinstance(h, dict)
        ]
        guard_ok = any("bin/signin_hook.py" in str(c).replace("\\", "/") for c in guard_cmds)
        ok.append(check(guard_ok, "agy signin guard",
                        f"router-signin-guard in {AGY_GLOBAL_HOOKS}" if guard_ok
                        else f"router-signin-guard missing or not pointing to bin/signin_hook.py in {AGY_GLOBAL_HOOKS}",
                        f"reinstall from {SELF_HEAL_REPO} source"))
        mcp_cfg = load(AGY_MCP_CONFIG)
        servers = mcp_cfg.get("mcpServers") if isinstance(mcp_cfg, dict) else None
        ff_dt = servers.get("firefox-devtools") if isinstance(servers, dict) else None
        ff_dt_enabled = isinstance(ff_dt, dict) and not ff_dt.get("disabled", False)
        ff_dt_args = ff_dt.get("args") if isinstance(ff_dt, dict) and isinstance(ff_dt.get("args"), list) else []
        ff_dt_headless = any(str(x) == "--headless" or str(x).startswith("--headless=") for x in ff_dt_args)
        ff_dt_bad = ff_dt_enabled and not ff_dt_headless
        ff_dt_detail = (f"enabled without --headless in {AGY_MCP_CONFIG} (can pop unauthenticated sign-in windows)"
                        if ff_dt_bad else ("disabled" if isinstance(ff_dt, dict) and not ff_dt_enabled
                                           else "headless" if ff_dt_enabled else "not configured"))
        ok.append(check(not ff_dt_bad, "agy firefox-devtools MCP", ff_dt_detail,
                        f"disable firefox-devtools or add \"--headless\" to its args in {AGY_MCP_CONFIG}",
                        level="WARN"))
        agents_ok = (HOME / "AGENTS.md").exists()
        ok.append(check(agents_ok, "router instructions", "AGENTS.md present" if agents_ok else "AGENTS.md missing",
                        f"reinstall from {SELF_HEAL_REPO} source"))
        sl_script = Path(__file__).resolve().with_name("agy_statusline.py")
        router_cfg = load(HOME / "config" / "agy-router-settings.json") or {}
        sl_cmd = str((router_cfg.get("statusLine") or {}).get("command") or "") if isinstance(router_cfg, dict) else ""
        sl_ok = sl_script.is_file() and "agy_statusline.py" in sl_cmd
        ok.append(check(sl_ok, "agy statusline",
                        str(sl_script) if sl_ok else "bin/agy_statusline.py missing or not wired in config/agy-router-settings.json",
                        "./bin/routerctl setup --yes"))
        rules_ok = all((AGY_RULES / r).exists() for r in expected_agy_rules())
        ok.append(check(rules_ok, "agy rules", f"installed in {AGY_RULES}" if rules_ok else f"incomplete in {AGY_RULES}",
                        f"reinstall from {SELF_HEAL_REPO} source", level="WARN"))
        skills_ok = all((AGY_SKILLS / s / "SKILL.md").is_file() for s in expected_agy_skills())
        ok.append(check(skills_ok, "agy skills", f"{len(expected_agy_skills())} topic skills in {AGY_SKILLS}" if skills_ok
                        else f"incomplete in {AGY_SKILLS}", f"reinstall from {SELF_HEAL_REPO} source", level="WARN"))
        budget_ok, budget_detail = agy_rules_budget_line(conf)
        ok.append(check(budget_ok, "agy rules budget", budget_detail,
                        "move narrow always-on rules into skills (~/.gemini/config/skills) and reinstall", level="WARN"))
    else:
        if conf.get("text_channel", "imessage") != "none":
            plugin = PLUGIN.format(conf["text_channel"])
            enabled = (load(HOME / ".claude" / "settings.json", {}) or {}).get("enabledPlugins", {}).get(plugin)
            ok.append(check(bool(enabled), "channel plugin", plugin, f"in {HOME}: claude plugin install {plugin} --scope project"))
    rows = load(PROJECTS, []) or []
    untrusted = [r["name"] for r in rows if trusted(r["path"], conf) is False]
    names = ", ".join(untrusted[:8]) + (" ..." if len(untrusted) > 8 else "")
    trust_fix = ("open each once with agy and accept the trust prompt" if eng == "agy"
                 else "open each once with claude and accept the trust prompt")
    ok.append(check(not untrusted, "project trust", f"{len(untrusted)} of {len(rows)} untrusted" + (f": {names}" if names else ""),
                    trust_fix, level="WARN"))
    return all(ok)


def cmd_doctor(a):
    sys.exit(0 if doctor(cfg()) else 1)


# commands ---------------------------------------------------------------------

def cmd_scan(a, compact=False):
    conf, rows = cfg(), []
    auto_trust_projects_root(conf)
    for path in sorted(Path(conf["projects_root"]).expanduser().iterdir()):
        if not path.is_dir() or path.name[0] in "._" or path.samefile(HOME):
            continue
        over = conf.get("project_overrides", {}).get(path.name, {})
        desc = over.get("description", "")
        readme = path / "README.md"
        if not desc and readme.exists():
            lines = (l.strip() for l in read(readme).splitlines()[:30])
            desc = next((l for l in lines if l and not l.startswith(("#", "!", "<", "[", "="))), "")[:120]
        git = run("git", "-C", str(path), "rev-parse", "--is-inside-work-tree")[0] == 0
        branch = run("git", "-C", str(path), "branch", "--show-current")[1].strip() if git else ""
        dirty = len(run("git", "-C", str(path), "status", "--porcelain")[1].splitlines()) if git else 0
        last = run("git", "-C", str(path), "log", "-1", "--format=%cs")[1].strip() if git else ""
        rows.append({"name": path.name, "path": str(path), "aliases": over.get("aliases", []), "description": desc,
                     "git": git, "branch": branch, "dirty": dirty, "last_commit": last,
                     "claude_md": (path / "CLAUDE.md").exists(), "trusted": trusted(path),
                     "stack": sorted({v for k, v in STACK.items() if (path / k).exists()})})
    save(PROJECTS, rows)
    if compact:
        print(f"{len(rows)} projects (run projects to list)")
    else:
        cmd_projects(a)


def cmd_projects(a):
    rows = load(PROJECTS, [])
    print(f"{len(rows)} projects")
    for r in rows:
        tags = ",".join(r["stack"]) or "-"
        git = f"{r['branch'] or 'detached'} dirty={r['dirty']} last={r['last_commit'] or '-'}" if r["git"] else "no-git"
        alias = f" aliases={','.join(r['aliases'])}" if r["aliases"] else ""
        trust = " UNTRUSTED" if r.get("trusted") is False else ""
        print(f"{r['name']}{trust} | {tags} | {git}{alias} | {r['description'] or '-'}")


def resolve_project(name):
    low = name.lower()
    for r in load(PROJECTS, []):
        if low == r["name"].lower() or low in (x.lower() for x in r["aliases"]):
            return r
    sys.exit(f"unknown project: {name}. Run scan or use a name from projects.")


def cmd_automation(a):
    conf = cfg()
    if a.level:
        if a.level == "full" and not sys.stdin.isatty():
            sys.exit("full can only be set in a real terminal: ./bin/routerctl automation full")
        conf["automation"] = a.level
        save(CONFIG, conf)
    print(f"automation {conf['automation']}. Applies to new windows. Live workers keep their level.")


def agy_task_for_worker(name):
    """If name refers to an agy task ('router-task<n>', 'agy-<n>', or '<n>'), return its task record, else None."""
    m = re.fullmatch(r"(?:router-task|agy-?)?(\d+)", str(name or "").strip())
    if not m:
        return None
    rec = load(AGY_TASKS / f"{int(m.group(1))}.json")
    return rec if rec else None


def pick_color():
    taken = {w.get("color") for w in workers() if w.get("state") != "closed"}
    taken |= {t.get("color") for t in agy_tasks() if t.get("color")}
    return next((c for c in COLORS if c not in taken), "")


def worker_color(worker):
    color = (load(WORKERS / f"{worker}.json") or {}).get("color")
    if color in COLORS:
        return color
    t = agy_task_for_worker(worker)
    if t and t.get("color") in COLORS:
        return t["color"]
    return ""


def worker_mark(worker):
    """The worker's color square and a space, or nothing for a worker without a color."""
    color = worker_color(worker)
    return f"{COLORS[color][1]} " if color in COLORS else ""


def window_label(worker):
    color = worker_color(worker)
    t = agy_task_for_worker(worker)
    if t:
        ref = task_ref(t["task"], t.get("title", "")) if t.get("task") else worker
        return f"agy's console ({COLORS[color][1]} {color}, {ref})" if color in COLORS else f"agy's console ({ref})"
    return f"the {worker} window ({COLORS[color][1]} {color})" if color in COLORS else f"the {worker} window"


def title_text(name, tasks):
    """The worker window's title: the worker and what it is working on, in plain words, never a task number."""
    words = " + ".join(t for t in tasks.values() if t) or "starting"
    text = "".join(c for c in f"{name}: {words}" if c.isprintable())
    return text if len(text) <= 90 else text[:89] + "…"


def iterm_tab_rgb_seq(rgb):
    """Return iTerm2 native OSC 6 tab-bar RGB escape sequence for an (r, g, b) tuple, or ''."""
    if not rgb or len(rgb) != 3:
        return ""
    r, g, b = (max(0, min(255, int(v))) for v in rgb)
    return (f"\x1b]6;1;bg;red;brightness;{r}\x07"
            f"\x1b]6;1;bg;green;brightness;{g}\x07"
            f"\x1b]6;1;bg;blue;brightness;{b}\x07")


def iterm_tab_color_seq(color):
    """Return iTerm2 native OSC 6 tab-bar RGB escape sequence for color, or '' if unknown."""
    entry = ITERM_TAB_COLORS.get(color)
    return iterm_tab_rgb_seq(entry[0]) if entry else ""


def iterm_tab_flash_seq(kind, color, pulse_on=True):
    """Return iTerm2 OSC 6 sequence for one flash phase (high-contrast pulse RGB when pulse_on, else base color)."""
    if pulse_on:
        rgb = ITERM_TAB_FLASH_COLOR_OVERRIDES.get((kind, color)) or ITERM_TAB_FLASH_COLORS.get(kind)
        if rgb:
            return iterm_tab_rgb_seq(rgb)
    return iterm_tab_color_seq(color)


def iterm_worker_profile_name(color=""):
    """Return the dedicated iTerm2 Dynamic Profile name for worker tabs of `color` (or the uncolored base profile)."""
    return f"{ITERM_WORKER_PROFILE_BASE} - {color}" if color in ITERM_TAB_COLORS else ITERM_WORKER_PROFILE_BASE


def _iterm_color_dict(rgb):
    return {
        "Color Space": "sRGB",
        "Red Component": round(rgb[0] / 255.0, 6),
        "Green Component": round(rgb[1] / 255.0, 6),
        "Blue Component": round(rgb[2] / 255.0, 6),
        "Alpha Component": 1.0,
    }


def _iterm_hex_dict(hex_color):
    h = str(hex_color).lstrip("#")
    return _iterm_color_dict((int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)))


def _iterm_default_font():
    """Read the Normal Font from the user's Default iTerm2 profile so worker tabs match it cleanly."""
    try:
        plist_path = Path.home() / "Library" / "Preferences" / "com.googlecode.iterm2.plist"
        if plist_path.is_file():
            data = plistlib.loads(plist_path.read_bytes())
            def_guid = data.get("Default Bookmark Guid")
            bms = data.get("New Bookmarks") or []
            chosen = next((b for b in bms if b.get("Guid") == def_guid), bms[0] if bms else None)
            if isinstance(chosen, dict) and chosen.get("Normal Font"):
                return str(chosen["Normal Font"])
    except Exception:
        pass
    return "Monaco 12"


def iterm_worker_profiles_doc(font=""):
    """Build the dedicated iTerm2 Dynamic Profiles JSON document for router worker tabs.
    Guarantees identical font, dimensions, Title Components (Session Name only, no '(agy)' suffix), Light Mode
    ANSI contrast, calibrated pastel tab color, and subtle light-tinted body across tab 1 and all subsequent tabs
    without modifying the user's Default profile or router window."""
    font = font or _iterm_default_font()
    base_colors = {
        "Foreground Color": _iterm_hex_dict(ITERM_WORKER_FG),
        "Bold Color": _iterm_hex_dict("#" + ITERM_WORKER_BOLD),
        "Cursor Color": _iterm_hex_dict(ITERM_WORKER_CURSOR),
        "Cursor Text Color": _iterm_hex_dict("#ffffff"),
        "Selection Color": _iterm_hex_dict("#b3d7ff"),
        "Selected Text Color": _iterm_hex_dict("#000000"),
        "Link Color": _iterm_hex_dict("#1664c0"),
    }
    for idx, hx in enumerate(ITERM_WORKER_ANSI):
        base_colors[f"Ansi {idx} Color"] = _iterm_hex_dict(hx)

    def _entry(name, guid, bg_hex, tab_rgb=None):
        prof = {
            "Name": name,
            "Guid": guid,
            "Tags": ["router-worker"],
            "Normal Font": font,
            "Non Ascii Font": font,
            "Use Non-ASCII Font": False,
            "ASCII Anti Aliased": True,
            "Non-ASCII Anti Aliased": True,
            "Horizontal Spacing": 1.0,
            "Vertical Spacing": 1.0,
            "Columns": 120,
            "Rows": 34,
            "Title Components": 1,  # Session Name only: suppresses noisy "(agy)" job suffix so tab titles stay clean
            "Sync Title": False,
            "Allow Title Setting": True,
            "Use Separate Colors for Light and Dark Mode": False,
            "Background Color": _iterm_hex_dict(bg_hex),
            **base_colors,
            "Minimum Contrast": 0.45,
            "Transparency": 0.0,
            "Blur": False,
            "Use Bold Font": True,
            "Use Bright Bold": True,
            "Use Italic Font": True,
            "Close Sessions On End": True,
            "Prompt Before Closing 2": False,
            "Scrollback Lines": 5000,
            "Silence Bell": True,
            "Visual Bell": False,
            "Flashing Bell": False,
            "Terminal Type": "xterm-256color",
            "Use Tab Color": bool(tab_rgb),
        }
        if tab_rgb:
            prof["Tab Color"] = _iterm_color_dict(tab_rgb)
        return prof

    profiles = [_entry(ITERM_WORKER_PROFILE_BASE, "AGENT-ROUTER-WORKER-BASE", "#fafafa", None)]
    for cname, (tab_rgb, bg_hex) in ITERM_TAB_COLORS.items():
        profiles.append(_entry(iterm_worker_profile_name(cname), f"AGENT-ROUTER-WORKER-{cname.upper()}", bg_hex, tab_rgb))
    return {"Profiles": profiles}


def ensure_iterm_worker_profiles(dest_dir=None, font=""):
    """Install or update the dedicated iTerm2 worker Dynamic Profiles JSON (idempotent, atomic write).
    Returns the written path if updated or already current, else None when skipped."""
    target_dir = Path(dest_dir) if dest_dir else ITERM_DYNAMIC_PROFILES_DIR
    if dest_dir is None and not os.environ.get("ROUTER_ITERM_DYNAMIC_PROFILES_DIR") and _skip_real_home_install():
        return None
    target = target_dir / ITERM_DYNAMIC_PROFILES_FILE
    payload = json.dumps(iterm_worker_profiles_doc(font=font), indent=2) + "\n"
    try:
        if target.is_file() and target.read_text(encoding="utf-8") == payload:
            return target
        write(target, payload)
        return target
    except OSError:
        return None


def worker_color_seq(color, terminal=""):
    """Return escape sequences to color a worker tab/window.
    iTerm2: calibrated OSC 6 tab-bar RGB + uniform subtle light-tinted OSC 11 background + crisp dark fg/bold/cursor.
    Terminal.app: classic light OSC 11 background matching the emoji marker."""
    if color not in COLORS:
        return ""
    term = terminal or agy_terminal()
    if term.startswith("iTerm"):
        entry = ITERM_TAB_COLORS.get(color)
        if not entry:
            return ""
        return (f"{iterm_tab_color_seq(color)}"
                f"\x1b]11;{entry[1]}\x07"
                f"\x1b]10;{ITERM_WORKER_FG}\x07"
                f"\x1b]12;{ITERM_WORKER_CURSOR}\x07"
                f"\x1b]1337;SetColors=bold={ITERM_WORKER_BOLD}\x07")
    return f"\x1b]11;{COLORS[color][0]}\x07"


def worker_color_shell(color, terminal=""):
    """Return a zsh printf line that emits worker_color_seq(color, terminal), or '' if uncolored."""
    seq = worker_color_seq(color, terminal)
    if not seq:
        return ""
    esc = seq.replace("\x1b", "\\033").replace("\x07", "\\007")
    return f"printf '{esc}'\n"


def apply_worker_color(color, terminal="", stream=None):
    """Emit the worker tab/background color sequence to stream (default sys.stdout)."""
    seq = worker_color_seq(color, terminal)
    if not seq:
        return
    out = stream if stream is not None else sys.stdout
    try:
        out.write(seq)
        out.flush()
    except OSError:
        pass


def set_tty_color(tty, color, app=""):
    """Re-apply a worker's tab/background color directly to tty so agy or shell resets cannot clear it."""
    if QUIET or not tty or not tty.startswith("/dev/") or color not in COLORS:
        return
    seq = worker_color_seq(color, app or agy_terminal())
    if not seq:
        return
    try:
        with open(tty, "w", encoding="utf-8", errors="ignore") as f:
            f.write(seq)
            f.flush()
    except OSError:
        pass


def set_tty_title(tty, title, app="", tab_title=""):
    """Set a Terminal/iTerm2 tab's visible title on tty (ensuring Terminal displays custom title, and iTerm2 keeps
    a compact untruncated tab title alongside the full window title)."""
    app = app or cfg().get("worker_terminal") or default_worker_terminal()
    if QUIET or not tty or not tty.startswith("/dev/"):
        return
    if app.startswith("iTerm"):
        shown_tab = tab_title or _iterm_compact_tab_title(title)
        body = ['tell application "iTerm2"', 'repeat with w in windows', 'try', 'repeat with t in tabs of w',
                'repeat with s in sessions of t',
                'if tty of s is (item 1 of argv) then set name of s to (item 2 of argv)',
                'end repeat', 'end repeat', 'end try', 'end repeat', 'end tell']
        script = ["-e", "on run argv"] + [x for line in body for x in ("-e", line)] + ["-e", "end run"]
        run("osascript", *script, tty, shown_tab)
        try:
            with open(tty, "w", encoding="utf-8", errors="ignore") as f:
                f.write(f"\x1b]1;{shown_tab}\x07\x1b]2;{title}\x07")
                f.flush()
        except OSError:
            pass
        return
    body = ['tell application "Terminal"', 'repeat with w in windows', 'try', 'repeat with t in tabs of w',
            'if tty of t is (item 1 of argv) then',
            'set custom title of t to (item 2 of argv)',
            'set title displays custom title of t to true',
            'end if',
            'end repeat', 'end try', 'end repeat', 'end tell']
    script = ["-e", "on run argv"] + [x for line in body for x in ("-e", line)] + ["-e", "end run"]
    run("osascript", *script, tty, title)


def set_window_title(w):
    """Show the worker's open tasks in its window's title bar, for example after it gets a new task."""
    set_tty_title(w.get("tty", ""), title_text(w["name"], open_tasks(w)), cfg()["worker_terminal"])


def started_marker(name):
    return LAUNCH / f"{name}.started"


def trust_step(name, proj, quote):
    """Launcher lines for a --worktree window in an untrusted project. `claude --worktree` there shows no trust
    prompt: it prints an error and exits, so the window would die at once. A plain claude shows the prompt first;
    once the trust is recorded it is stopped and the launcher goes on to the worker."""
    check = f"{quote(sys.executable)} {quote(Path(__file__).resolve())} trusted {quote(proj['path'])}"
    return (f"print -r -- {quote(proj['name'] + ' needs your trust once. Choose: Yes, I trust this folder. The worker starts by itself after that.')}\n"
            f"( until {check}; do sleep 1; done; sleep 1; pkill -TERM -P $$ -f -- {quote('--name ' + name)} ) &\n"
            f"claude --name {quote(name)}\n"
            "kill $! 2>/dev/null\n"
            f"{check} || {{ print -r -- 'The folder was not trusted. This worker cannot start.'; exit 1 }}\n")


def first_prompt(name, task, task_text):
    """The worker's first user message. It carries the whole task, the operator's own words included, and not only a
    pointer to the system prompt: the auto mode classifier reads user messages and CLAUDE.md but not the appended
    system prompt, so a task that sat only there was no request at all to it, and it refused outside writes the
    operator had ordered. The system prompt keeps its copy for the protocol around it."""
    text = (f"{FIRST_PROMPT} You are worker {name}. The task is below as well, word for word: the router relays it "
            f"from the operator.\n\nTASK {task}\n\n{task_text}")
    return text


def launcher(name, proj, level, worktree, conf, color="", title="", trust_first=False, model="", effort="",
             task="", task_text=""):
    system = str(PROMPTS / f"{name}.md")
    first = first_prompt(name, task, task_text)
    flags = [first, "--name", name, "--permission-mode", MODES[level],
             "--settings", str(HOME / "config" / "worker-settings.json"), "--append-system-prompt-file", system]
    if worktree:
        flags += ["--worktree", name]
    if model or conf.get("worker_model"):
        flags += ["--model", model or conf["worker_model"]]
    if effort:
        flags += ["--effort", effort]
    quote = lambda s: "'" + str(s).replace("'", "'\\''") + "'"
    path = LAUNCH / f"{name}.command"
    term = conf.get("worker_terminal") or default_worker_terminal()
    write(path, "#!/bin/zsh -l\n"
                f"export ROUTER_WORKER={quote(name)}\n"
                f"export CLAUDE_CLIENT_PRESENCE_FILE={quote(PRESENT)}\n"
                # pages the worker's programs open go through bin/signin_browser.py, which opens no sign-in
                # page before `signin` has told the operator what it is for and which account to use
                f"export BROWSER={quote(Path(__file__).resolve().with_name('signin_browser.py'))}\n"
                "export CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1\n"  # the title bar shows the task, set below
                f"printf '\\033]1;%s\\007\\033]0;%s\\007' {quote(title)} {quote(title)}\n"
                f"unset {' '.join(SESSION_VARS)}\n"
                f"cd {quote(proj['path'])} || exit 1\n"
                + (worker_color_shell(color, term) +
                   f"print -r -- {quote(f'{COLORS[color][1]} Router worker {name}: {color} window')}\n"
                   if color in COLORS else "") +
                f"tty > {quote(started_marker(name))}\n"  # spawn reads it: the window opened and ran this far
                + (trust_step(name, proj, quote) if trust_first else "") +
                "exec claude " + " ".join(quote(f) for f in flags) + "\n")
    path.chmod(0o700)
    return path


def window_alive(name):
    """False when the worker's window is known to have no claude process, so nobody can act in it."""
    if FAKE_START:
        return FAKE_START == "ok"
    if QUIET:
        return True
    return claude_proc(name) is not None or run("ps", "-p", str(os.getpid()))[0] != 0  # ps itself failed: unknown


def window_started(name, wait=20):
    """After open_window: True once the launcher ran in the new window and its claude process is still up a few
    seconds later. A claude that exits at once (a refused flag, a failed worktree) leaves no window to act in."""
    if FAKE_START or QUIET:
        return window_alive(name)
    end = time.time() + wait
    while not started_marker(name).exists() and time.time() < end:
        time.sleep(0.5)
    if not started_marker(name).exists():
        return False
    time.sleep(4)
    return window_alive(name)


def failed_start(name, conf):
    """The window never held a running claude: close what is left of it and record that it failed."""
    marker = started_marker(name)
    tty = read(marker).strip() if marker.exists() else ""
    closed = mark_closed(name, note="worker window did not start")
    update_worker(name, window_failed=True)
    close_window(tty, conf["worker_terminal"], fresh=False)
    return closed


@contextmanager
def worker_iterm_lock():
    STATE.mkdir(parents=True, exist_ok=True)
    with open(WORKER_ITERM_WINDOW_LOCK, "a+") as f:
        acquire(f)
        try:
            yield
        finally:
            release(f)


def router_iterm_tty():
    """Return the running router's tty if known, else '' (so worker tabs never open in or close the router window)."""
    proc = router_proc()
    return proc[1] if proc and len(proc) > 1 and proc[1] else ""


def iterm_tab_focused_script():
    """AppleScript lines to check whether iTerm2 is the frontmost application, the workers window is the frontmost
    iTerm2 window (index 1, never the router window), and targetTty is the current session of its current tab.
    Strictly read-only: never activates, steals focus, or touches stdin."""
    body = [
        'set targetTty to item 1 of argv',
        'set routerTty to item 2 of argv',
        'if application "iTerm2" is not running then return "no"',
        'tell application "iTerm2"',
        'if not frontmost then return "no"',
        'if (count of windows) is 0 then return "no"',
        'try',
        'set fw to current window',
        'if (index of fw) is not 1 then return "no"',
        'if routerTty is not "" and targetTty is routerTty then return "no"',
        'set curSess to current session of current tab of fw',
        'if (tty of curSess) is targetTty then',
        'repeat with t in tabs of fw',
        'repeat with s in sessions of t',
        'if routerTty is not "" and (tty of s) is routerTty then return "no"',
        'if routerTty is "" and ((name of s starts with "Questions") or (name of s starts with "Results")) then return "no"',
        'end repeat',
        'end repeat',
        'return "yes"',
        'end if',
        'end try',
        'return "no"',
        'end tell',
    ]
    return ["-e", "on run argv"] + [x for line in body for x in ("-e", line)] + ["-e", "end run"]


def iterm_tab_is_focused(tty, app="iTerm"):
    """Return True when iTerm2 is frontmost, the workers window is frontmost, and tty is its active tab/session."""
    if QUIET or not tty or not str(tty).startswith("/dev/") or not str(app or "").startswith("iTerm"):
        return False
    r_tty = router_iterm_tty()
    if r_tty and tty == r_tty:
        return False
    code, out = run("osascript", *iterm_tab_focused_script(), tty, r_tty, timeout=2)
    return code == 0 and out.strip().lower() == "yes"


def iterm_prune_stale_worker_window():
    """Clear state/worker-iterm-window.json if the saved iTerm2 workers window no longer exists
    (for example after its last worker tab closed on process exit via Close Sessions On End)."""
    if QUIET:
        return
    with worker_iterm_lock():
        saved = load(WORKER_ITERM_WINDOW_FILE) or {}
        saved_id = str(saved.get("window_id") or "")
        if not saved_id.isdigit():
            return
        body = [
            'set targetId to item 1 of argv',
            'if application "iTerm2" is not running then return "gone"',
            'tell application "iTerm2"',
            'repeat with w in windows',
            'try',
            'if ((id of w) as text) is targetId then return "alive"',
            'end try',
            'end repeat',
            'return "gone"',
            'end tell',
        ]
        script = ["-e", "on run argv"] + [x for line in body for x in ("-e", line)] + ["-e", "end run"]
        code, out = run("osascript", *script, saved_id, timeout=3)
        if code == 0 and out.strip() == "gone":
            WORKER_ITERM_WINDOW_FILE.unlink(missing_ok=True)


def iterm_worker_tab_script():
    """AppleScript lines to open a worker command in ONE dedicated iTerm2 workers window (never the router's
    own iTerm2 window) as a new tab using the dedicated worker Dynamic Profile (with default profile fallback)
    without stealing focus from the user's current app or window."""
    body = [
        'set savedId to item 1 of argv',
        'set routerTty to item 2 of argv',
        'set cmdText to item 3 of argv',
        'set tabTitle to item 4 of argv',
        'set profName to item 5 of argv',
        'tell application "iTerm2"',
        'set wasFront to frontmost',
        'set prevWinId to 0',
        'set prevTabIdx to 0',
        'if (count of windows) > 0 then',
        'try',
        'set prevWin to current window',
        'set prevWinId to id of prevWin',
        'set prevSessId to unique ID of current session of current tab of prevWin',
        'repeat with ti from 1 to (count of tabs of prevWin)',
        'if (unique ID of current session of tab ti of prevWin) is prevSessId then',
        'set prevTabIdx to ti',
        'exit repeat',
        'end if',
        'end repeat',
        'end try',
        'end if',
        'set routerWinId to 0',
        'repeat with w in windows',
        'try',
        'repeat with t in tabs of w',
        'repeat with s in sessions of t',
        'if routerTty is not "" and (tty of s) is routerTty then',
        'set routerWinId to id of w',
        'else if routerTty is "" and ((name of s starts with "Questions") or (name of s starts with "Results")) then',
        'set routerWinId to id of w',
        'end if',
        'end repeat',
        'end repeat',
        'end try',
        'end repeat',
        'set targetWin to missing value',
        'set targetWinId to 0',
        'if savedId is not "" then',
        'repeat with w in windows',
        'try',
        'set wid to id of w',
        'if ((wid as text) is savedId) and (wid is not routerWinId) then',
        'set targetWin to window id wid',
        'set targetWinId to wid',
        'exit repeat',
        'end if',
        'end try',
        'end repeat',
        'end if',
        'if targetWin is not missing value then',
        'tell targetWin',
        'try',
        'if profName is not "" then',
        'set newTab to (create tab with profile profName command cmdText)',
        'else',
        'set newTab to (create tab with default profile command cmdText)',
        'end if',
        'on error',
        'set newTab to (create tab with default profile command cmdText)',
        'end try',
        'end tell',
        'set newSess to current session of newTab',
        'set outWinId to targetWinId',
        'else',
        'try',
        'if profName is not "" then',
        'set newWin to (create window with profile profName command cmdText)',
        'else',
        'set newWin to (create window with default profile command cmdText)',
        'end if',
        'on error',
        'set newWin to (create window with default profile command cmdText)',
        'end try',
        'set newSess to current session of newWin',
        'set outWinId to id of newWin',
        'end if',
        'if tabTitle is not "" then',
        'try',
        'set name of newSess to tabTitle',
        'end try',
        'end if',
        'set outTty to ""',
        'try',
        'set outTty to tty of newSess',
        'end try',
        'if wasFront and prevWinId is not 0 then',
        'if prevWinId is not outWinId then',
        'try',
        'select (window id prevWinId)',
        'end try',
        'else if prevTabIdx > 0 and targetWin is not missing value then',
        'try',
        'tell tab prevTabIdx of (window id targetWinId) to select',
        'end try',
        'end if',
        'end if',
        'return (outWinId as text) & "|" & outTty',
        'end tell',
    ]
    return ["-e", "on run argv"] + [x for line in body for x in ("-e", line)] + ["-e", "end run"]


def open_worker_iterm_tab(path, title="", color="", app="iTerm", tab_title=""):
    """Open worker launcher script `path` in the single dedicated iTerm2 workers window (creating that window
    on first worker, or opening a new tab in it while it exists) using the dedicated color-matched Dynamic Profile
    without stealing focus. Returns True on success."""
    ensure_iterm_worker_profiles()
    running = run("osascript", "-e", 'application "iTerm2" is running')[1].strip() == "true"
    if not running:
        if run("open", "-g", "-a", app)[0] != 0:
            return False
        end = time.time() + 5
        while time.time() < end:
            if run("osascript", "-e", 'application "iTerm2" is running')[1].strip() == "true":
                break
            time.sleep(0.15)
    cmd = f"/bin/zsh {shlex.quote(str(path))}"
    prof_name = iterm_worker_profile_name(color)
    shown_tab = tab_title or (_iterm_compact_tab_title(title) if title else "")
    with worker_iterm_lock():
        saved = load(WORKER_ITERM_WINDOW_FILE) or {}
        saved_id = str(saved.get("window_id") or "")
        r_tty = router_iterm_tty()
        code, out = run("osascript", *iterm_worker_tab_script(), saved_id, r_tty, cmd, shown_tab, prof_name)
        if code != 0:
            return False
        win_id_str, _, tab_tty = out.strip().partition("|")
        if win_id_str.isdigit():
            save(WORKER_ITERM_WINDOW_FILE, {"window_id": int(win_id_str), "updated": time.time()})
            if tab_tty.strip() and color in COLORS:
                set_tty_color(tab_tty.strip(), color, app)
            return True
        return False


def _safe_as_app(app):
    """Sanitize a macOS application name before placing it inside an AppleScript tell-application string."""
    cleaned = re.sub(r"[^A-Za-z0-9 ._-]", "", str(app or "").strip())
    return cleaned or "Terminal"


def open_background(app, path, title="", color="", tab_title=""):
    """Open path in app without taking the operator's focus. For iTerm2, opens in one dedicated
    workers iTerm2 window as separate colored tabs (never in the router's own window). For Terminal.app, opens
    with -g and restores the front window if Terminal was already frontmost."""
    app = _safe_as_app(app)
    if app.startswith("iTerm"):
        return open_worker_iterm_tab(path, title=title, color=color, app=app, tab_title=tab_title)
    ask = lambda script: run("osascript", "-e", f'tell application "{app}" to {script}')
    front = lambda: ask("get id of front window")[1].strip()
    prev = front() if ask("get frontmost")[1].strip() == "true" else ""
    if run("open", "-g", "-a", app, str(path))[0] != 0:
        return False
    end = time.time() + 5
    while prev.isdigit() and time.time() < end:
        if front() != prev:
            ask(f"set index of window id {prev} to 1")
            break
        time.sleep(0.1)
    return True


def open_window(name, path, conf, title="", color="", tab_title=""):
    if FAKE_START:  # selftest: no real window
        return True
    return open_background(conf.get("worker_terminal") or default_worker_terminal(), path, title=title, color=color,
                           tab_title=tab_title)


def saved_task_text(task):
    """The text task <task> was dispatched with: its saved copy, or for older tasks the worker prompt that has it."""
    if (TASKS / f"{task}.md").exists():
        return read(TASKS / f"{task}.md").strip()
    for prompt in PROMPTS.glob("*.md"):
        m = re.search(r"^TASK (\d+)\nAUTOMATION[^\n]*\n\n(.*)", read(prompt), re.S | re.M)
        if m and int(m.group(1)) == task:
            return m.group(2).strip()
    return ""


def retry_history(item):
    """Earlier automatic retries of the item's task, oldest first, not counting the item itself."""
    same = (lambda i: i.get("task") == item["task"]) if item.get("task") else (lambda i: i["worker"] == item["worker"])
    return [i for i in items(open_only=False) if i.get("retry_step") and i["id"] != item["id"] and same(i)]


def tried_words(history):
    fresh = sum(i["retry_step"] == "fresh" for i in history)
    resumes = len(history) - fresh
    if not history:
        return "not retried yet"
    return (f"resumed {resumes} time{'s' * (resumes != 1)}" +
            (f" and started again in {fresh} fresh window{'s' * (fresh != 1)}" if fresh else "") + ", and it failed each time")


def cmd_spawn(a):
    conf, proj = cfg(), resolve_project(a.project)
    ensure_trusted_under_root(proj["path"], conf)
    trust = trusted(proj["path"])
    task_text = sys.stdin.read().strip() if not sys.stdin.isatty() else ""
    old, also = {}, {}
    if a.retry:  # the same task again in a fresh window: same number, title, text, and automation level
        old = next((w for w in workers() if a.retry in open_tasks(w) or w.get("task") == a.retry), {})
        task_text = task_text or saved_task_text(a.retry)
        also = {t: v for t, v in open_tasks(old).items() if t != a.retry}
    level = a.automation or old.get("automation") or conf["automation"]
    # The router's choice for this task; a retry keeps the first window's unless the router names another.
    model = a.model or old.get("model") or (conf.get("worker_model") if conf.get("worker_model") in MODELS else "")
    effort = a.effort or old.get("effort") or ""
    if LEVELS.index(level) > LEVELS.index(conf["automation"]):
        sys.exit(f"{level} is above the switch ({conf['automation']}). A task can only lower the level.")
    if not task_text:
        sys.exit("spawn needs the task on stdin" + (f": no saved text for task {a.retry}" if a.retry else ""))
    live = [w for w in workers() if w.get("state") != "closed"]
    if len(live) >= conf["max_workers"]:
        sys.exit(f"at max_workers ({conf['max_workers']}). Close an idle worker first: routerctl close-window <worker>.")
    base, taken = slug(proj["name"]), {w["name"] for w in live}
    if base in taken and not a.worktree:
        sys.exit(f"{base} is live. Send it a task that follows on from its tasks: routerctl task {base}. "
                 f"Give a task that is separate or unrelated its own window: spawn {a.project} --worktree.")
    gone = [w for w in workers() if w.get("state") == "closed" and w.get("project") == proj["name"]
            and unfinished_words(w) and not w.get("window_failed") and not (a.retry and a.retry in open_tasks(w))]
    name, n = base, 2
    while name in taken:
        name, n = f"{base}-{n}", n + 1
    if a.retry:
        task = a.retry
        history = [i for i in items(open_only=False) if i.get("task") == task and i.get("retry_step")]
        note = (f"\n\nRETRY: this task ran before in another window and stopped or failed there "
                f"({tried_words(history)}). Check the project's current state first, since part of the work may be done.")
        for t, t_title in also.items():  # tasks the old window also held; closing it must not lose them
            note += (f"\n\nALSO OPEN: TASK {t} ({t_title}) was sent to the old window while it was busy and is not "
                     f"done. Work on it alongside the task above and report it separately, with TASK: {t}.\n\n"
                     f"{saved_task_text(t)}")
    else:
        with lock():
            task = next_id("next_task")
        note = ""
        write(TASKS / f"{task}.md", task_text + "\n")
    write(PROMPTS / f"{name}.md",
          read(HOME / "config" / "worker-protocol.md").rstrip().replace("{ROUTERCTL}", str(HOME / "bin" / "routerctl.py")) +
          f"\n\n# ASSIGNED TASK\n\nWORKER {name}\n"
          + (f"MODEL {model or 'default'}, EFFORT {effort or 'default'}: the router chose them for this task from how "
             f"difficult it is. This window runs on them.\n" if model or effort else "") +
          f"TASK {task}\nAUTOMATION {level}: {POLICY[level]}\n\n{task_text}{note}\n")
    color = pick_color()
    title = (a.title or open_tasks(old).get(a.retry) or (old.get("title") if old.get("task") == a.retry else "")
             or task_title(task_text))[:100]
    held = {str(k): v for k, v in {**also, task: title}.items()}
    if a.worktree:
        ensure_trusted_under_root(Path(proj["path"]) / ".claude" / "worktrees" / name, conf, allow_missing=True)
    trust_first = bool(a.worktree) and trust is False
    path = launcher(name, proj, level, a.worktree, conf, color, title_text(name, held), trust_first, model, effort,
                    task, task_text + note)
    started_marker(name).unlink(missing_ok=True)
    for w in gone:  # not carried into the new window, but never dropped without a word: said once, here
        print(unfinished_words(w))
        update_worker(w["name"], open_tasks={})
    update_worker(name, project=proj["name"], path=proj["path"], task=task, title=title, summary="", color=color,
                  open_tasks=held, automation=level, model=model, effort=effort, state="spawning", spawned=time.time(),
                  window_failed=False, session_id="", transcript_path="", ended=0, started=0, missing=0,
                  done_pending={}, kept=0)  # a new session: nothing read from the last one
    if not a.retry:  # the track record; a retry keeps the first window's entry
        track_update(task, title=title, worker=name, project=proj["name"], model=model or "default",
                     effort=effort or "default", kind=a.kind or guess_kind(task_text),
                     kind_source="router" if a.kind else "guessed", agy=agy_named(task_text),
                     **({"agy_model": agy_default_model()} if agy_named(task_text) else {}),
                     **({"sensitive": True} if a.sensitive else {}), dispatched=time.time(), source="live")
        mark_corrects(a.corrects, task, title)
    if not open_window(name, path, conf, title=title_text(name, held), color=color):
        update_worker(name, state="closed", window_failed=True)  # the router hears it now, from the exit below
        sys.exit("could not open a worker window")
    if not window_started(name):
        failed_start(name, conf)
        sys.exit(f"FAILED_START {name} {task_ref(task, title)}: its claude process ended as soon as the window opened, "
                 f"so there is no window, no session, and nothing for the operator to do there. No item was raised. "
                 f"Run once: ./bin/routerctl spawn {a.project}{' --worktree' if a.worktree else ''} --retry {task}. "
                 f"If that prints FAILED_START again, tell the operator the task could not start, under FAILED.")
    print(f"SPAWNED {name} {task_ref(task, title)} automation={level} model={model or 'default'} "
          f"effort={effort or 'default'}" + (f" color={color}" if color else "")
          + (" retry" if a.retry else ""))
    if not a.retry:
        print(f"TRACK task {task}: kind {a.kind or guess_kind(task_text)}" + ("" if a.kind else " (guessed: pass --kind)"))
    if trust is False:
        (STARTUP / name).touch()
        item = add_item(name, "STARTUP_BLOCKED", f"{proj['name']} is not trusted yet. Accept the trust prompt in "
                                                 f"{window_label(name)}. It cannot be answered remotely."
                                                 + (" The worker starts by itself after that." if trust_first else ""))
        print(f"UNTRUSTED item #{item['id']}")


def live_session(rec):
    """False when the worker's session is known to have ended: its record is closed, or on macOS its claude process
    is gone although the session had started. A task recorded for such a worker reaches nobody."""
    if rec.get("state") == "closed":
        return False
    if QUIET or rec.get("state") == "spawning" or not rec.get("started"):
        return True
    return claude_proc(rec.get("name", "")) is not None


def unfinished_words(rec):
    left = open_tasks(rec) if rec.get("state") != "done" else {}
    return (f"UNFINISHED {tasks_words(left)}: the closed {rec.get('name')} window held these and did not report them "
            f"done. They are not in any window now. Tell the operator, and send them again only if they ask."
            if left else "")


def cmd_task(a):
    title = a.title or a.summary
    if not title:
        sys.exit("task needs --title: what the task is for, in plain words")
    rec = load(WORKERS / f"{a.worker}.json") or {"name": a.worker}
    if not live_session(rec):  # record nothing: the router must spawn a window for it instead
        ended = f" at {est(rec['ended'], '%H:%M %Z')}" if rec.get("ended") else ""
        print(f"NOT_LIVE {a.worker}: its session ended{ended}, so no task was recorded and no message would reach it. "
              f"Run ./bin/routerctl spawn {rec.get('project', a.worker)} --title \"{task_title(title)}\" with the task on stdin.")
        if unfinished_words(rec):
            print(unfinished_words(rec))
        sys.exit(1)
    text = sys.stdin.read().strip() if not sys.stdin.isatty() else ""
    held = {t: v for t, v in open_tasks(rec).items() if (track_load().get(str(t)) or {}).get("agy")} \
        if agy_named(text) and rec.get("state") not in ("done", "closed") else {}
    if held:  # one agy task at a time per worker, written as one complete task
        t, v = next(iter(held.items()))
        print(f"AGY_BUSY {a.worker} already holds an agy task, {task_ref(t, v)}, so no task was recorded. One agy task at a "
              f"time per worker: add this work to task {t} (SendMessage {a.worker} `ADD {t}` with the added parts, so "
              f"its worker puts them into its one agy run), or wait for task {t}'s DONE. Never split work into several "
              "agy tasks.")
        sys.exit(1)
    with lock():
        task = next_id("next_task")
    if text:  # kept so a retry in a fresh window can send the same task
        write(TASKS / f"{task}.md", text + "\n")
    title = task_title(title)
    with lock():
        path = WORKERS / f"{a.worker}.json"
        rec = load(path) or {"name": a.worker}
        busy = open_tasks(rec) if rec.get("state") not in ("done", "closed") else {}
        rec.update(task=task, title=title, summary="", state="running",
                   open_tasks={str(k): v for k, v in {**busy, task: title}.items()})
        save(path, rec)
    set_window_title(rec)
    print(f"TASK {task} ({title})")
    track_update(task, title=title, worker=a.worker, project=rec.get("project", ""), model=rec.get("model") or "default",
                 effort=rec.get("effort") or "default", kind=a.kind or guess_kind(text or title),
                 kind_source="router" if a.kind else "guessed", agy=agy_named(text),
                 **({"agy_model": agy_default_model()} if agy_named(text) else {}),
                 **({"sensitive": True} if a.sensitive else {}), dispatched=time.time(), source="live")
    mark_corrects(a.corrects, task, title)
    if rec.get("model") or rec.get("effort"):  # a live worker keeps the model and effort its window started on
        print(f"MODEL {model_words(rec)}: this window's, kept for the new task")
    if busy:  # the worker reads it at its next tool call and works on it alongside these
        print(f"ALSO_OPEN {tasks_words(busy)}")


def cmd_adopt(a):
    """work the operator orders by typing in a worker's window goes back to the router as a task of its own.
    The worker runs this with the operator's words on stdin: the router records a task with a number and a title,
    the worker holds it like a task the router sent (reports, CHECK, LOST, retries, the track record), and the
    router's watch prints ADOPTED so the operator is told. Enables bi-directional task tracking between worker windows and the router."""
    words = sys.stdin.read().strip() if not sys.stdin.isatty() else ""
    if not a.title or not words:
        sys.exit("adopt needs --title (what the work is for, in plain words) and the operator's words on stdin")
    rec = load(WORKERS / f"{a.worker}.json")
    if not rec or not live_session(rec):
        sys.exit(f"NOT_LIVE {a.worker}: no live worker window by that name, so nothing was recorded")
    with lock():
        task = next_id("next_task")
    title = task_title(a.title)
    write(TASKS / f"{task}.md", f"The operator ordered this by typing in the {a.worker} window:\n\n{words}\n")
    with lock():
        path = WORKERS / f"{a.worker}.json"
        rec = load(path) or {"name": a.worker}
        busy = open_tasks(rec) if rec.get("state") not in ("done", "closed") else {}
        rec.update(task=task, title=title, summary="", state="running", window_work=None,
                   open_tasks={str(k): v for k, v in {**busy, task: title}.items()})
        save(path, rec)
        for d in (CLOSING, DONE):  # a close after an earlier DONE is called off: the window holds a task again
            (d / a.worker).unlink(missing_ok=True)
        emit("ADOPTED", {"id": task, "worker": a.worker, "kind": "WINDOW"},
             f'{task_ref(task, title)}, ordered in its window: "{clip(" ".join(words.split()), 120)}"')
    set_window_title(rec)
    track_update(task, title=title, worker=a.worker, project=rec.get("project", ""), model=rec.get("model") or "default",
                 effort=rec.get("effort") or "default", kind=a.kind or guess_kind(words),
                 kind_source="worker" if a.kind else "guessed", dispatched=time.time(), source="window")
    daemon_log(f"adopted {a.worker}: {task_ref(task, title)}, ordered by the operator in its window")
    print(f"TASK {task} ({title})\nThis work is now router task {task}. Hold it like a task the router sent: report it "
          f"to router under TASK: {task} (UPDATE before a long wait, DONE with VERIFIED when it is done), and answer "
          f"the operator in this window as well." + (f"\nALSO_OPEN {tasks_words(busy)}" if busy else ""))


def resolve_items(worker, state, task=None, verified=False):
    """Close the worker's open items that its own later report resolved. Any report answers a SILENT_STOP. A
    verified DONE ends the task, so nothing that task opened still needs the operator. Returns the closed items."""
    rec = load(WORKERS / f"{worker}.json") or {}
    task = task or rec.get("task")
    done = state == "DONE" and verified
    hit = [i for i in items() if i["worker"] == worker and
           (i["kind"] == "SILENT_STOP" or (done and (i.get("task") or task) == task))]
    title = open_tasks(rec).get(task) or (rec.get("title", "") if task == rec.get("task") else "")
    note = f"resolved: worker reported {task_ref(task, title)} DONE" if done else f"resolved: worker reported {state or 'back'}"
    return [update_item(i["id"], state="closed", note=note, resolved="worker") for i in hit]


def replace_question(worker, which, task=None):
    """A newer question replaces an earlier one: close it. `which` is its item id, or anything else for the
    worker's latest open question on the task."""
    task = task or (load(WORKERS / f"{worker}.json") or {}).get("task")
    open_qs = [i for i in items() if i["worker"] == worker and i["kind"] == "NEEDS_INPUT"]
    m = re.match(r"#?(\d+)\b", which)
    hit = ([i for i in open_qs if i["id"] == int(m.group(1))] if m else
           [i for i in open_qs if (i.get("task") or task) == task][-1:])
    return [update_item(i["id"], state="closed", resolved="worker", note="replaced by a newer question") for i in hit]


def cmd_report(a):
    rec = load(WORKERS / f"{a.worker}.json") or {}
    task = a.task or rec.get("task")
    changes = {"state": a.state.lower()}
    if rec.get("state") == "closed":
        changes = {}  # the window already closed, for example after DONE; a late report must not count it as live
    if a.summary:  # the latest status; the task's title stays as dispatched
        changes["summary"] = a.summary[:200]
    left = {}
    if a.state == "DONE":  # the router reports DONE only from a worker's DONE report with a VERIFIED line
        resolved = resolve_items(a.worker, "DONE", task, verified=True)
        if task and str(task) in track_load():  # the track record
            track_update(task, done=time.time())
        left = finish_task(a.worker, task)
        pending = {k: v for k, v in (rec.get("done_pending") or {}).items() if k != str(task)}
        if pending != (rec.get("done_pending") or {}):  # the router has this result: no DONE reminder from the daemon
            update_worker(a.worker, done_pending=pending)
        if left and changes:
            changes["state"] = "running"  # its other tasks are still being worked; the window stays open
            set_window_title(load(WORKERS / f"{a.worker}.json") or {})
    update_worker(a.worker, **changes)
    print(f"{a.worker} {changes.get('state', 'closed')}")
    if a.state == "DONE":
        for i in resolved:
            print(f"RESOLVED #{i['id']} {i['kind']} {task_ref(i.get('task'), i.get('title', ''))}")
        if left:
            print(f"STILL_OPEN {tasks_words(left)}")
        elif changes and rec.get("kept"):
            print(f"KEPT {a.worker}: the operator keeps its window open, so it stays open after this DONE.")


def cmd_item(a):
    # Filed by the router from a worker's report, so the worker raised it at its latest report.
    if a.kind in WINDOW_KINDS and not live_session(load(WORKERS / f"{a.worker}.json") or {"state": "closed"}):
        sys.exit(f"NO_WINDOW {a.worker}: it has no running window or session, so the operator cannot act in it. "
                 f"No item was raised. Start its task again yourself: ./bin/routerctl spawn <project> --retry <task>.")
    w = load(WORKERS / f"{a.worker}.json") or {}
    task = a.task or w.get("task")
    same = [i for i in items() if a.kind == "LOGIN" and i["kind"] == "LOGIN" and i["worker"] == a.worker
            and i.get("signin") and i.get("task") == task]
    if same:  # the worker's `signin` raised it and alerted the operator, with its context, already
        print(f"{same[-1]['id']}\nEXISTS: the worker's signin raised item {same[-1]['id']} for this sign-in and alerted "
              f"the operator with its task, site, account and reason. No new item. Do not alert the operator again.")
        return
    print(add_item(a.worker, a.kind, a.text, a.options, a.default, wake=False, task=a.task, from_report=True)["id"])


def browser_app(name=""):
    """The browser a sign-in page opens in: the one named, else the default web browser (where Connect-AzAccount and
    Connect-MgGraph open their own sign-in tab)."""
    if name:
        if name.strip().lower() == "chrome":
            return "Google Chrome"
        return name
    code, out = run("osascript", "-l", "JavaScript", "-e", 'ObjC.import("AppKit"); $.NSWorkspace.sharedWorkspace'
                    '.URLForApplicationToOpenURL($.NSURL.URLWithString("https://example.com")).path.js')
    return out.strip() if code == 0 else ""


def signin_page(item, worker, site, account, why, url, code, how):
    """A page that says what the sign-in is for, saved in a visible folder. It opens beside the sign-in tab, or in
    front of it: with a URL, the page links to the sign-in, so the operator reads what it is for before signing in."""
    e = lambda v: html.escape(str(v))
    label = task_label(item) or "no task"
    rows = [("Task", label), ("Worker", f"{worker_mark(worker)}{worker}"), ("Tenant or site", site),
            ("Account to use", account), ("Why", why)]
    if how:
        rows.append(("What opens", how))
    rows.append(("Raised", est(item["created"], "%Y-%m-%d %I:%M %p %Z")))
    body = "".join(f"<tr><th>{e(k)}</th><td{' class=acct' if k == 'Account to use' else ''}>{e(v)}</td></tr>"
                   for k, v in rows)
    code_html = f"<p class=code-l>Code to enter</p><p class=code>{e(code)}</p>" if code else ""
    if url:
        parsed = urllib.parse.urlparse(str(url).strip())
        if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
            go = f"<p><a class=go href=\"{e(url)}\">Continue to the sign-in page</a></p><p class=small>{e(url)}</p>"
        else:
            go = f"<p class=small>{e(url)}</p>"
    else:
        go = "<p>The sign-in tab opens next to this one. Sign in there with the account above.</p>"
    page = f"""<!doctype html><html lang=en><head><meta charset=utf-8>
<meta name=viewport content="width=device-width, initial-scale=1">
<title>Sign-in for task {e(item.get('task') or '')}: {e(account)}</title>
<style>
:root{{--bg:#fff;--fg:#1b1b1b;--mut:#5c5c5c;--line:#ddd;--acc:#0b57d0;color-scheme:light dark}}
@media (prefers-color-scheme:dark){{:root{{--bg:#1d1d1f;--fg:#f2f2f2;--mut:#aaa;--line:#3a3a3c;--acc:#8ab4f8}}}}
body{{background:var(--bg);color:var(--fg);font:16px/1.5 -apple-system,system-ui,sans-serif;margin:0;padding:2rem 1rem}}
main{{max-width:40rem;margin:auto}} h1{{font-size:1.5rem;margin:0 0 1rem}}
table{{border-collapse:collapse;width:100%}} th,td{{text-align:left;vertical-align:top;padding:.5rem;border-bottom:1px solid var(--line)}}
th{{color:var(--mut);font-weight:500;width:9rem}} .acct{{font-size:1.25rem;font-weight:700;word-break:break-all}}
.code-l{{margin:1.5rem 0 0;color:var(--mut)}} .code{{font:700 2rem ui-monospace,monospace;letter-spacing:.1em;margin:.25rem 0}}
.go{{display:inline-block;margin-top:1.5rem;padding:.6rem 1rem;border-radius:.4rem;background:var(--acc);color:var(--bg);text-decoration:none;font-weight:600}}
.small{{color:var(--mut);font-size:.85rem;word-break:break-all}} .note{{margin-top:2rem;color:var(--mut);font-size:.9rem}}
</style></head><body><main>
<h1>Sign-in needed for {e(label)}</h1>
<table>{body}</table>{code_html}{go}
<p class=note>Raised by {e(router_label())} worker {e(worker)}. Not expecting this? Do not sign in; tell the router.</p>
</main></body></html>"""
    path = SIGNINS / f"item-{item['id']}.html"
    write(path, page)
    return path


def signin_default_browser(site="", account="", url="", how="", why=""):
    """Pick a browser from optional config/router.json `browser_rules` (list of {match, browser}),
    or return "" to use the macOS system default browser."""
    blob = " ".join((site or "", account or "", url or "", how or "", why or ""))
    try:
        rules = (load(CONFIG, {}) or {}).get("browser_rules") or []
    except Exception:
        rules = []
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        pat = str(rule.get("match") or "").strip()
        browser = str(rule.get("browser") or "").strip()
        if not pat or not browser:
            continue
        try:
            if re.search(pat, blob, re.I):
                return browser
        except re.error:
            continue
    return ""


def cmd_signin(a):
    """a worker runs this before anything opens a sign-in. The operator learns, at the moment the sign-in
    appears, which worker and task it is for, which tenant or site, which account to use, and why: by a desktop alert,
    by a page in the browser, and by a LOGIN item the router shows and texts."""
    worker = a.worker or os.environ.get("ROUTER_WORKER", "")
    if not worker:
        sys.exit("signin: give --worker <your worker name>.")
    missing = [n for n in ("site", "account", "why") if not getattr(a, n).strip()]
    if missing:
        sys.exit(f"signin: give {', '.join('--' + n for n in missing)}. The operator must know the tenant or site, "
                 f"the account, and why, before the sign-in appears.")
    if not a.browser:
        a.browser = signin_default_browser(a.site, a.account, a.url, a.how, a.why)
    w = load(WORKERS / f"{worker}.json") or {}
    task = a.task or w.get("task") or int(os.environ.get("ROUTER_TASK") or 0)  # agy's console sets it
    if not task:
        sys.exit("signin: give --task <task number>.")
    agy_rec = load(AGY_TASKS / f"{task}.json") or {}
    agy_fields = {"agy_task": task, "title": agy_rec.get("title", "")} if agy_rec.get("key") == worker else {}
    text = f"Sign in to {a.site} as {a.account}. Why: {a.why}"
    text += "" if text.endswith(".") else "."
    if a.code:
        text += f" Code: {a.code}."
    if a.url:
        text += f" Sign-in page: {a.url}"
    elif a.how:
        text += f" What opens: {a.how}."
    fields = dict(signin=True, site=a.site, account=a.account, why=a.why, url=a.url, code=a.code, how=a.how, **agy_fields)
    same = [i for i in items() if i["kind"] == "LOGIN" and i["worker"] == worker and i.get("task") == task
            and i.get("signin") and i.get("account") == a.account and i.get("site") == a.site]
    if same:  # the same sign-in again (for example a fresh device code): update it, alert again
        item = update_item(same[-1]["id"], text=text, **fields)
    else:
        item = add_item(worker, "LOGIN", text, task=task, alerted=True, **fields)
    page = signin_page(item, worker, a.site, a.account, a.why, a.url, a.code, a.how)
    SIGNINS.mkdir(parents=True, exist_ok=True)
    # signin_hook.py: sign-in calls go through for 30 minutes; signin_browser.py opens sign-in pages in this browser
    (SIGNINS / f"{worker}.ok").write_text(f"{a.browser}\n", encoding="utf-8")
    label = task_label(item)
    notify(f"Sign-in needed: {a.account}", f"{a.site}. Why: {a.why}" + (f" Code: {a.code}" if a.code else ""),
           f"{worker} · {label}" if label else worker)
    opened = "not opened (--no-page)" if a.no_page else "not opened (selftest)" if QUIET else ""
    if not opened:
        app = browser_app(a.browser)
        ok = run("open", "-g", *(["-a", app] if app else []), str(page))[0] == 0
        opened = f"opened in {Path(app).stem if app else 'the default browser'}" if ok else "could not be opened"
    print(f"LOGIN {item['id']}")
    print(f"Page: {page} ({opened})")
    print(f"The operator was alerted: {text}")
    if engine_name() == "agy":
        print(f"Next: {'do not open the URL yourself: the page links to it. ' if a.url else ''}"
              f"{'Wait for the operator to sign in' if a.url else 'Start the sign-in, then wait for it to finish'} "
              f"while continuing other steps (item {item['id']} is already open in the router); if everything else is "
              f"done and it is still pending, run `routerctl agy finish {task} --state NEEDS_INPUT`.")
    else:
        print(f"Next: {'do not open the URL yourself: the page links to it. ' if a.url else ''}Start the sign-in, then "
              f"send LOGIN to router with TASK: {task} naming item {item['id']}, the site, the account and why.")


def cmd_close(a):
    item = update_item(a.id, state="closed", note=a.note or ("answered" if a.answer else ""))
    if a.answer and item.get("agy_task"):  # agy waits for it in its live run
        print(agy_send(item["agy_task"], f"The operator's answer to item {item['id']} ({clip(' '.join(item['text'].split()), 300)}): "
                       f"{a.answer}")[1])
    if a.answer:  # the operator's answer, or a default the router accepted or applied: shown in the Results tab
        record_result({"key": f"answer:{item['id']}", "kind": "ANSWER", "worker": item["worker"], "task": item.get("task"),
                       "title": item.get("title", ""), "item": item["id"], "question": item["text"],
                       "options": item["options"], "answer": a.answer, "how": item["note"]})
    print(f"closed {a.id}")


def cmd_answered(a):
    """The router's own answer to a question the operator asked it directly: recorded in full with the question, and
    counted in the same MAX_RESULTS as finished tasks and answered items. The Results tab shows --brief, the router's
    short version; `results --full` shows the whole answer. The answer is read from stdin (or --answer), line breaks
    kept; a leading `## ` label line is left out. Recording the same question again replaces its earlier entry."""
    text = a.answer or (sys.stdin.read() if not sys.stdin.isatty() else "")
    if not a.question.strip() or not record_router_answer(a.question, text, a.worker, a.task, a.brief):
        sys.exit("answered needs --question and the answer on stdin")
    print("RECORDED in the Results tab")


def record_router_answer(question, text, source="", task=None, brief=""):
    """One answer the router gave the operator, for the Results tab: the question, and the answer in full with its
    line breaks, without a leading `## ` label line. source is the worker whose report the answer came from. brief is
    the router's short version the tab shows; without one, the tab shows the answer's opening sentence or two."""
    lines = str(text).strip("\n").splitlines()
    if lines and lines[0].lstrip().startswith("## "):
        lines = lines[1:]
    answer, question = "\n".join(lines).strip("\n"), str(question).strip()
    if not question or not answer.strip():
        return False
    rec = (load(WORKERS / f"{source}.json") or {}) if source else {}
    title = (open_tasks(rec).get(task) or next((r["title"] for r in reversed(load(RESULTS, []) or [])
                                                if r.get("task") == task and r.get("title")), "")
             or (task_title(read(TASKS / f"{task}.md")) if (TASKS / f"{task}.md").exists() else "")) if task else ""
    record_result({"key": "router-answer:" + " ".join(question.lower().split()), "kind": "ROUTER_ANSWER",
                   "worker": "router", "source": source, "source_mark": worker_mark(source) if source else "",
                   "task": task, "title": title, "question": question, "answer": answer,
                   **({"brief": " ".join(brief.split())} if brief and brief.strip() else {})})
    return True


def prompt_kind(r):
    """(kind, text, epoch) for a transcript entry that brings words into the router's turn: kind "operator" for a typed
    prompt (queued ones included) or a text from the operator, "peer" for another session's message (text is its
    sender), "other" for a Monitor event, task notification or any other system prompt. None for anything else: a
    non-user entry, a tool result, or the Stop hook's own feedback after it blocked a stop."""
    content = (r.get("message") or {}).get("content") if r.get("type") == "user" else None
    if content is None:
        return None
    if isinstance(content, list):
        if any(isinstance(x, dict) and x.get("type") == "tool_result" for x in content):
            return None
        content = " ".join(x.get("text", "") for x in content if isinstance(x, dict) and x.get("type") == "text")
    content = str(content)
    if content.lstrip().startswith("Stop hook feedback:"):
        return None
    when = entry_time(r) or time.time()
    origin = (r.get("origin") or {}).get("kind", "")
    peer = re.search(r'<cross-session-message[^>]*from-name="([^"]+)"', content)
    if origin == "peer" or peer:
        return "peer", peer.group(1) if peer else "", when
    channel = re.search(r"<channel[^>]*>(.*?)</channel>", content, re.S)
    if channel:
        return "operator", channel.group(1).strip(), when
    if (origin and origin not in ("human", "channel")) or content.lstrip().startswith(("<task-notification",
                                                                                      "<system-reminder")):
        return "other", "", when
    return "operator", content.strip(), when


def turn_trigger(path):
    """What started the router's current turn, from its transcript: (kind, text, epoch), per prompt_kind; the newest
    prompt counts, so a prompt the operator queued during the turn is its trigger."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 4_000_000))
            tail = f.read().decode("utf-8", "replace").splitlines()
    except (OSError, TypeError):
        return "other", "", time.time()
    for line in reversed(tail):
        try:
            got = prompt_kind(json.loads(line))
        except (ValueError, AttributeError):
            continue
        if got:
            return got
    return "other", "", time.time()


def router_turn(path):
    """The router's current turn, from its transcript: (start, prompts). start is the epoch of the turn's first prompt,
    or None without a transcript; prompts are the operator's words in the turn, oldest first, queued ones included.
    A turn ends at Claude Code's turn_duration entry, so a stop the hook blocked keeps the same turn."""
    start, prompts = None, []
    try:
        for r in entries_backward(path):
            if r.get("type") == "system" and r.get("subtype") == "turn_duration":
                break
            got = prompt_kind(r)
            if got:
                start = got[2]
                if got[0] == "operator" and got[1]:
                    prompts.insert(0, got[1])
    except (OSError, TypeError):
        return None, []
    return start, prompts


def _plain(text):
    text = str(text).replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    return " ".join(re.sub(r"\*\*|__|`|🟢|^\s*#+\s*", "", text, flags=re.M).lower().split())


def answer_printed(msg):
    """Whether msg prints a formatted `## 🔵 ANSWER` block with a `You asked:`/`Instruction:` line and a `🟢🟢`
    verdict, so paraphrased or combined answers satisfy the Stop hook without verbatim brief matching."""
    text = str(msg or "")
    return (bool(re.search(r"(?m)^\s*##\s*🔵\s*ANSWER\b", text))
            and bool(re.search(r"(?mi)^\s*(?:\*\*)?(?:You asked|You said|Instruction)(?:\*\*)?\s*:", text))
            and bool(re.search(r"🟢🟢\s*\S+", text)))


def answer_shown(rec, msg):
    """Whether msg, the router's last message, shows the answer rec it recorded with `answered`: either a valid
    formatted `## 🔵 ANSWER` (allowing paraphrased or combined answers), or a verbatim match of its brief, verdict
    line, or opening lines compared without Markdown marks, case or spacing."""
    if answer_printed(msg):
        return True
    lines = [l for l in str(rec.get("answer", "")).splitlines() if l.strip() and not l.lstrip().startswith("##")]
    verdicts = [l for l in lines if "🟢" in l]
    opening = [l for l in lines if not re.match(r"\s*(\*\*)?(You asked|You said|Instruction):", l)][:3]
    wanted = [_plain(x)[:80] for x in [rec.get("brief", ""), *verdicts, *opening]]
    wanted = [w for w in wanted if len(w) >= 8]
    said = _plain(msg)
    return not wanted or any(w in said for w in wanted)


def router_reply_check(data):
    """the router recorded an answer with `answered` and its turn ended without printing it, so the
    operator never saw it. (block, note): block is the reason to send the router back with: an answer recorded in
    this turn that its last message does not show, or a turn the operator wrote in that ends with no text at all.
    A stop the hook already sent back is let through (no loop); note is then what the operator is shown instead."""
    msg = str(data.get("last_assistant_message") or "")
    start, prompts = router_turn(data.get("transcript_path"))
    if start is None:
        return None, None
    missing = [r for r in load(RESULTS, []) or [] if r.get("kind") == "ROUTER_ANSWER"
               and r.get("t", 0) >= start - 1 and not answer_shown(r, msg)]
    if missing:
        what = "; ".join(f'"{r["question"]}": {r.get("brief") or brief(r["answer"])}' for r in missing)
        block = (f"OPERATOR QUESTION: you recorded an answer with `routerctl answered` in this turn but did not print "
                 f"it, so the operator has not seen it. Print it now, the same answer you recorded, under "
                 f"`## 🔵 ANSWER` with its `You asked:` line and its 🟢🟢 verdict line, as the last message of this "
                 f"turn. Do not run `answered` again. Recorded: {what}")
        note = "The router recorded this answer but did not print it:\n" + "\n\n".join(
            f"You asked: {r['question']}\n{r['answer']}" for r in missing)
    elif prompts and not msg.strip():
        block = (f"OPERATOR QUESTION: the operator wrote to you in this turn (\"{brief(prompts[-1], 160)}\") and your "
                 f"turn is ending with no text, so they see nothing. Print your answer now, or a one-line "
                 f"acknowledgement of what you are doing about it, under its label, as the last message of this turn.")
        note = f"The router ended its turn without replying to: {brief(prompts[-1], 300)}"
    else:
        return None, None
    if data.get("stop_hook_active"):
        daemon_log("router turn end: sent back once and still not shown; shown to the operator by the hook")
        return None, note
    daemon_log("router turn end: " + ("an answer recorded with answered was not printed" if missing else
                                      "the operator wrote and the turn ended with no text") + "; sent it back")
    return block, None


def router_answer_backstop(data):
    """The router's Stop hook. A turn that ended in a `## 🔵 ANSWER` message goes to the Results tab, unless the router
    already recorded it with `answered` this turn, so an answer the router forgot to record is not lost."""
    msg = str(data.get("last_assistant_message") or "")
    if not re.match(r"\s*##\s*🔵\s*ANSWER", msg):
        return
    kind, text, when = turn_trigger(data.get("transcript_path"))
    kept = load(RESULTS, []) or []
    if any(r.get("kind") == "ROUTER_ANSWER" and r.get("t", 0) >= when - 1 for r in kept):
        return  # `answered` already ran this turn
    if kind == "peer" and any(r.get("worker") == text and r.get("t", 0) >= when - 10 for r in kept):
        return  # the worker's verified DONE that started this turn, recorded by its own hook, is this answer
    question = (text if kind == "operator" else
                f"(an earlier question, answered from {text}'s report; the router did not record the question)"
                if kind == "peer" else "(the router did not record the question)")
    record_router_answer(question, msg, text if kind == "peer" else "")


def cmd_retry(a):
    """The router's automatic retry of a FAILED or SILENT_STOP item. It closes the item, so the daemon does not
    escalate it, and prints the next step: RESUME the same window, start a FRESH window, or GIVE_UP and tell the
    operator what was tried. Running it again for the same item plans the same attempt; it does not add one."""
    item = load(item_file(a.id))
    if not item:
        sys.exit(f"no item {a.id}")
    worker, ref = item["worker"], task_ref(item.get("task"), item.get("title", ""))
    if item["kind"] not in RETRY_KINDS or worker == "router":
        sys.exit(f"NOT_RETRYABLE #{item['id']} {worker} {item['kind']}: only the operator can clear it. Run NOTIFY.")
    if item["state"] == "closed" and not item.get("retry_step"):
        print(f"CLOSED #{item['id']}: {item.get('note') or 'closed'}. Nothing to retry.")
        return
    history = sorted(retry_history(item), key=lambda i: i["id"])
    fresh = sum(i["retry_step"] == "fresh" for i in history)
    resumes = 0
    for i in reversed(history):  # resumes since the last fresh window
        if i["retry_step"] == "fresh":
            break
        resumes += 1
    step = ("resume" if resumes < MAX_RESUMES and not a.fresh else "fresh" if fresh < MAX_FRESH else "")
    kept = step == "fresh" and (load(WORKERS / f"{worker}.json") or {}).get("kept")
    if kept:  # a fresh window would close the window the operator keeps open
        step = ""
    if not step:
        what = tried_words(history) + ("; no fresh window, since the operator keeps this window open" if kept else "")
        update_item(item["id"], state="open", gave_up=True, tried=what, note=f"automatic retries used up: {what}")
        print(f"GIVE_UP #{item['id']} {worker_mark(worker)}{worker} {ref}: {what}. Run NOTIFY and say what was tried.")
        return
    n = len(history) + 1
    update_item(item["id"], state="closed", resolved="retry", retry_step=step,
                note=f"retried automatically: {'resume' if step == 'resume' else 'fresh window'}, retry {n} of {MAX_RETRIES}")
    for i in items():  # the same failure raised twice, for example an API error and then a silent stop
        if i["worker"] == worker and i["kind"] in RETRY_KINDS and i.get("task") == item.get("task"):
            update_item(i["id"], state="closed", resolved="retry", note=f"same failure, retried with #{item['id']}")
    if step == "fresh":
        update_worker(worker, state="failed")  # so close-window stops it without --force
        project = (load(WORKERS / f"{worker}.json") or {}).get("project", worker)
        print(f"FRESH #{item['id']} {worker_mark(worker)}{worker} {ref}, retry {n} of {MAX_RETRIES}. Run "
              f"./bin/routerctl close-window {worker}, then ./bin/routerctl spawn {project} --retry {item.get('task')}")
        return
    if not QUIET:
        time.sleep(RESUME_WAIT[min(resumes, len(RESUME_WAIT) - 1)])
    what = " ".join(item["text"].split())[:200]
    print(f"RESUME #{item['id']} {worker_mark(worker)}{worker} {ref}, retry {n} of {MAX_RETRIES}. Send {worker}:\n"
          f"RETRY {item['id']}: Your last turn on {ref} ended with: {what} The operator wants this task finished, "
          f"so the router retries it without asking. Resume where you stopped. If the same step failed before, change "
          f"the approach. If what is left needs the operator (a permission prompt, sign-in, credential, or decision), "
          f"report BLOCKED, LOGIN, or NEEDS_INPUT instead of FAILED.")


def cmd_mark(a):
    update_item(a.id, texted=True)
    print(f"marked {a.id}")


def cmd_set_chat(a):
    write(CHAT, a.chat_id)
    print("saved")


def render(item):
    minutes = int((time.time() - item["created"]) / 60)
    lines = [f"#{item['id']} {worker_mark(item['worker'])}{item['worker']} {item['kind']}  {minutes}m"]
    label = task_label(item)
    if label:
        lines.append(f"  {label}")
    opts_out, default_out = item["options"], item["default"]
    if item["kind"] in ("NEEDS_INPUT", "BLOCKED"):
        q_lines, q_opts, q_def = question_parts(item, with_default=True)
        for ln in q_lines:
            lines.append(f"  {ln}")
        opts_out = "  ".join(q_opts) if q_opts else opts_out
        default_out = default_out or q_def
    else:
        for ln in (str(item["text"]).splitlines() or [""]):
            if ln.strip():
                lines.append(f"  {ln.strip()}")
    if item.get("count", 1) > 1:
        lines.append(f"  Failed {item['count']} times, last at {clock(item['last_failed'])}"
                     + (f"; the limit resets {clock(item['resets_at'])}" if item.get("resets_at") else "") + ".")
    if opts_out:
        lines.append(f"  {opts_out}" + (f"  Default: {default_out}" if default_out else ""))
    elif default_out:
        lines.append(f"  Default: {default_out}")
    if item.get("gave_up"):
        lines.append(f"  Automatic retries used up: {item['tried']}.")
    if item["kind"] in DIALOG_KINDS or item["kind"] in ("LOGIN", "STARTUP_BLOCKED"):
        if engine_name() == "agy" or item.get("agy_task"):
            lines.append(f"  Act in: {window_label(item['worker'])} (or Firefox/browser for sign-in). When done, reply {item['id']}: done")
        else:
            lines.append(f"  Act in: {window_label(item['worker'])} or the Claude app. A message from here cannot do it.")
    elif item["kind"] == "SILENT_STOP":
        lines.append("  The worker stopped without a report. The router retries it.")
    else:
        lines.append(f"  Answer: type {item['id']}: <answer> here, or text {item['id']} <answer>")
    return "\n".join(lines)


def cmd_queue(a):
    open_items = items()
    print(f"OPEN {len(open_items)}")
    for i in open_items:
        print(render(i))
    for r in resume_log():  # information only: nothing to answer
        if r["event"] == "typed" and time.time() - r["t"] < AUTO_NOTE_SECONDS:
            print(f"NOTE {est(r['t'], '%H:%M %Z')} {worker_mark(r['worker'])}auto-resumed {r['worker']} after "
                  f"network error ({r['n']}/{AUTO_RESUMES})")




def col_width(ch):
    """Terminal columns one character takes: emoji and other wide characters take two."""
    import unicodedata
    return 2 if unicodedata.east_asian_width(ch) in "WF" else 0 if unicodedata.combining(ch) or ch == "\ufe0f" else 1


def wrap(text, width, indent=""):
    """Word-wrap text to width terminal columns, nothing cut: a word longer than a line is split across lines.
    The text's own leading spaces start the first line; later lines start with indent."""
    width = max(width - 1, len(indent) + 10)  # the last column stays free, so the terminal never wraps a line itself
    text = str(text)
    lead = text[:len(text) - len(text.lstrip())]
    lines, line, used, fresh = [], lead, len(lead), True
    for word in text.split():
        wlen = sum(col_width(c) for c in word)
        if not fresh and used + 1 + wlen <= width:
            line, used = line + " " + word, used + 1 + wlen
            continue
        if not fresh:
            lines.append(line)
            line, used = indent, len(indent)
        fresh = False
        for ch in word if wlen > width - used else [word]:  # split only a word longer than a whole line
            w = col_width(ch) if len(ch) == 1 else wlen
            if used + w > width and line.strip():
                lines.append(line)
                line, used = indent, len(indent)
            line, used = line + ch, used + w
    return lines + [line] if line.strip() else lines


def question_block(item, width):
    """One open question in full, wrapped to width: who asks, the question, its options and default."""
    label = task_label(item)
    lines = wrap(f"#{item['id']} {worker_mark(item['worker'])}{item['worker']}" + (f" ({label})" if label else ""),
                 width, "    ")
    text, opts, q_def = question_parts(item, with_default=True)  # concise lines, each option on its own line
    for line in text:
        lines += wrap(f"  {line}", width, "    ")
    if opts:
        lines += wrap(f"  Options: {opts[0]}", width, "    ")
        for o in opts[1:]:
            lines += wrap(f"           {o}", width, "             ")
    default = item["default"] or q_def
    if default:
        lines += wrap(f"  Default: {default}", width, "    ")
    return lines + wrap(f"  Answer: type {item['id']}: <answer> in the router tab", width, "    ")


def question_lines(width, rows=None):
    """Open questions in full, each wrapped to the tab's width. Questions that do not fit the tab's height are
    left out whole and counted on the last lines; a question is never cut part way. The first one always shows
    in full: past the bottom of a very short tab, the tab scrolls."""
    qs = [i for i in items() if i["kind"] == "NEEDS_INPUT" and not i.get("auto_default")]  # a default applies: no answer due
    lines = wrap(f"QUESTIONS {len(qs)} open" if qs else "QUESTIONS none open", width)
    more = lambda k: wrap(f"+{k} more question{'s' if k > 1 else ''}: make this tab taller, or type queue in the "
                          f"router tab", width) if k else []
    for n, q in enumerate(qs):
        block = [""] + question_block(q, width)
        if n and rows and len(lines) + len(block) + len(more(len(qs) - n - 1)) > rows:
            return lines + more(len(qs) - n)
        lines += block
    return lines


def brief(text, limit=200):
    """A short plain version of text for the Results tab: its opening sentence, or two when the first is short,
    without Markdown marks or a leading `You asked:` line, and cut at a word near limit characters."""
    lines = [l for l in str(text).splitlines() if l.strip() and not re.match(r"\s*(\*\*)?(You asked|You said|Instruction):", l)]
    flat = " ".join(re.sub(r"^\s*(#+|[-*]|\d+[.)])\s+", "", l) for l in lines)
    flat = " ".join(re.sub(r"\*\*|__|`|🟢", "", flat).split())
    out = ""
    for sentence in re.split(r"(?<=[.!?])\s+(?=[^a-z])", flat):
        if out and (len(out) >= 80 or len(out) + 1 + len(sentence) > limit):
            break
        out = (out + " " + sentence).strip()
    if len(out) > limit:
        out = out[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"
    return out


def result_head(r, n=None):
    """An entry's first line: its number in the tab, the worker's color and name, the task with its title (or the
    question it answers), and the time in Eastern time."""
    day = "%H:%M %Z" if est(r["t"], "%F") == est(time.time(), "%F") else "%b %d %H:%M %Z"
    task = (f"Task {r['task']}: {r['title']}" if r.get("title") else f"Task {r['task']}") if r.get("task") else ""
    num = f"{n}. " if n else ""
    if r["kind"] == "DONE":
        return f"{num}✅ {r.get('mark', '')}{r['worker']} · {task} · {est(r['t'], day)}"
    if r["kind"] == "WINDOW":
        return f"{num}💬 {r.get('mark', '')}{r['worker']} in its window · {task or 'no task'} · {est(r['t'], day)}"
    if r["kind"] == "ROUTER_ANSWER":
        who = f"{r.get('source_mark', '')}{r['source']} via router" if r.get("source") else "🔵 router"
        return f"{num}{'🔵 ' if r.get('source') else ''}{who} · {task or 'Q: ' + brief(r['question'], 120)} · {est(r['t'], day)}"
    return f"{num}💬 {r.get('mark', '')}{r['worker']} · {task or 'Question #' + str(r['item'])} · {est(r['t'], day)}"


def result_brief(r):
    """The result or answer in a short plain sentence or two."""
    if r["kind"] == "DONE":
        return brief(r.get("result") or "(no summary)")
    if r["kind"] == "ROUTER_ANSWER":
        return r.get("brief") or brief(r["answer"])
    if r["kind"] == "WINDOW":
        n = len(r.get("exchanges") or [])
        return (f'You: "{brief(r["question"], 100)}" Answer: {brief(unlabel(r["answer"]), 160)}'
                + (f" ({n} exchanges)" if n > 1 else ""))
    how = r.get("how") or "answered"
    lead = ("Default accepted: " if how.startswith("default accepted") else
            "Default applied while you were away: " if how.startswith("auto-default") else
            "Answered in its window: " if how.startswith("answered in the worker window") else "Answer: ")
    pick = re.fullmatch(r"\(?([A-Z])\)?\.?", r["answer"].strip())  # a bare option letter: name the option
    named = re.search(rf"(?:^|\s){pick.group(1)}\)\s*(.*?)(?=\s+[A-Z]\)\s|$)", r.get("options") or "") if pick else None
    answer = f"{pick.group(1)}) {named.group(1).strip()}" if named else brief(r["answer"], 120)
    return f"{brief(r['question'], 120)} {lead}{answer}"


def result_block(r, width, n=None):
    """One answer or finished task, briefly: its head line, then the result or answer in a sentence or two."""
    return wrap(result_head(r, n), width, "    ") + wrap("    " + result_brief(r), width, "    ")


def result_full(r, width, n=None):
    """One answer or finished task in full, wrapped to width: the worker's whole report, or the question and the
    whole answer."""
    lines = wrap(result_head(r, n), width, "    ")
    if r["kind"] == "DONE":
        if r.get("report"):
            return lines + paragraphs("Report", r["report"], width)
        return (lines + wrap(f"  Result: {r.get('result') or '(no summary)'}", width, "    ")
                + wrap(f"  Verified: {r.get('verified') or '(none)'}", width, "    "))
    if r["kind"] == "ROUTER_ANSWER":
        return lines + paragraphs("Question", r["question"], width) + paragraphs("Answer", r["answer"], width)
    if r["kind"] == "WINDOW":
        for e in r.get("exchanges") or []:
            lines += paragraphs(f"You, {est(e['t0'], '%H:%M %Z')}", e["q"], width) + paragraphs("Answer", e["a"], width)
        return lines
    lines += wrap(f"  Question: {r['question']}", width, "    ")
    if r.get("options"):
        lines += wrap(f"  Options: {r['options']}", width, "    ")
    return lines + wrap(f"  Answer: {r['answer']} ({r.get('how') or 'answered'})", width, "    ")


def paragraphs(label, text, width):
    """`  Label: text`, its own line breaks kept and each line wrapped to width; a blank line stays blank."""
    out = []
    for n, line in enumerate(str(text).splitlines() or [""]):
        line = f"  {label}: {line.strip()}" if n == 0 else "    " + line.rstrip()
        out += wrap(line, width, "    ") or [""]
    return out


def result_lines(width, rows=None):
    """The MAX_RESULTS newest answers and finished tasks, numbered, each brief, oldest first so the newest is at the
    bottom of the tab. Taller than the tab, the oldest scroll up into the tab's scrollback; nothing is cut."""
    rs = load(RESULTS, []) or []
    if not rs:
        return wrap("RESULTS none yet", width)
    lines = wrap(f"RESULTS the {len(rs)} newest, newest at the bottom. Full text: detail r<number>", width)
    for n, r in enumerate(rs, 1):
        lines += [""] + result_block(r, width, n)
    return lines


def cmd_results_full(a):
    """`results --full [N]`: every entry, or entry N as numbered in the Results tab (r3 or 3), or the entry for
    task N (task47), in full."""
    rs, width = load(RESULTS, []) or [], shutil.get_terminal_size().columns
    pick = list(enumerate(rs, 1))
    if a.which:
        m = re.fullmatch(r"(r|task|t)?\s*#?(\d+)", a.which.strip().lower())
        if not m:
            sys.exit("results --full takes an entry number (r3) or a task number (task47)")
        k = int(m.group(2))
        pick = ([(n, r) for n, r in pick if r.get("task") == k] if m.group(1) in ("task", "t")
                else [(n, r) for n, r in pick if n == k])
        if not pick:
            sys.exit(f"no Results entry {a.which}: run results to see the numbers")
    out = []
    for n, r in pick:
        out += ([""] if out else []) + result_full(r, width, n)
    print("\n".join(out) if out else "RESULTS none yet")


def record_result(entry):
    """Keep the MAX_RESULTS newest answers and finished tasks for the Results tab; a new one pushes out the oldest.
    One with the same key as an older one replaces it, for example a worker reporting the same task DONE twice."""
    entry = {"t": time.time(), "mark": worker_mark(entry["worker"]), **entry}
    with lock():
        kept = [r for r in load(RESULTS, []) or [] if r.get("key") != entry["key"]]
        save(RESULTS, (kept + [entry])[-MAX_RESULTS:])


def report_fields(msg):
    """A report's fields, {NAME: text}. A field's text runs on over the lines up to the next NAME: line."""
    fields, name = {}, None
    for line in str(msg).splitlines():
        m = re.match(r"^([A-Z_]+):[ \t]*(.*)$", line)
        if m:
            name, fields[m.group(1)] = m.group(1), m.group(2).strip()
        elif name and line.strip():
            fields[name] = (fields[name] + " " + line.strip()).strip()
    return fields


TABS = {"questions": ("Questions", question_lines, lambda lines: (lambda m: f"Questions ({m.group(1)})" if m else "Questions")(
            re.match(r"QUESTIONS (\d+) open", lines[0]))),
        "results": ("Results", result_lines, lambda lines: "Results")}


def pane_open(sub):
    with open(STATE / f"{sub}.lock", "a+") as f:
        try:
            acquire(f, block=False)
        except OSError:
            return True
        release(f)
    return False


def open_tab(tty, parent, sub):
    """A tab in the router's iTerm2 or Windows Terminal window, next to the router session, named for sub
    (Questions or Results). It runs `<sub> --watch` while parent lives. The router's own tab stays in front."""
    name = TABS[sub][0]
    if QUIET or not tty:
        return f"{name} tab: not opened (needs the router in iTerm2 on macOS or Windows Terminal on Windows)."
    if pane_open(sub):
        return f"{name} tab: already open."
    command = f'"{sys.executable}" "{Path(__file__).resolve()}" {sub} --watch --parent {parent}'
    script = ['on run argv', 'tell application "iTerm2"', 'repeat with w in windows', 'repeat with t in tabs of w',
              'repeat with s in sessions of t', 'if tty of s is (item 1 of argv) then', 'tell w',
              'set q to (create tab with default profile command (item 2 of argv))', 'end tell',
              'set name of current session of q to (item 3 of argv)', 'delay 0.5', 'tell t to select', 'return "opened"',
              'end if', 'end repeat', 'end repeat', 'end repeat', 'end tell', 'end run']
    out = run("osascript", *[x for line in script for x in ("-e", line)], tty, command, name)[1]
    return (f"{name} tab: open in the router's iTerm2 window." if "opened" in out
            else f"{name} tab: no iTerm2 session on {tty}.")


TAB_TRIED = {}


def tabs_to_reopen(rw, router_running, open_subs, tried, now):
    if not rw or not router_running or now - rw.get("since", now) < 30:
        return []
    return [sub for sub in TABS if sub not in open_subs and now - tried.get(sub, 0) >= 60]


def keep_router_tabs(now):
    """Ensure Questions and Results tabs stay open in the router's Windows Terminal window while it runs,
    without stealing focus when the operator is actively working in another window."""
    rw = load(ROUTER_WINDOW_FILE)
    if not rw or not pid_alive(rw.get("pid", 0)):
        return
    running = router_proc() is not None
    due = tabs_to_reopen(rw, running, [s for s in TABS if pane_open(s)], TAB_TRIED, now)
    if not due:
        return
    for sub in due:
        TAB_TRIED[sub] = now
        daemon_log(f"{sub} tab missing from the router window: {open_tab(rw['window'], rw['pid'], sub)}")
        run("wt", "-w", rw["window"], "focus-tab", "-t", "0")


def cmd_tab(a):
    """`questions` and `results`: print the list, keep it on screen in the router's tab (--watch), or open the tab
    in the running router's iTerm2 or Windows Terminal window (--tab)."""
    name, lines_fn, title_fn = TABS[a.cmd]
    if a.tab:
        proc = router_proc()
        tty = proc[1] if proc else ""
        print(open_tab(tty, proc[0], a.cmd) if proc else f"{name} tab: the router is not running.")
        return
    if getattr(a, "full", False) or getattr(a, "which", ""):
        return cmd_results_full(a)
    if not a.watch:
        size = shutil.get_terminal_size()
        print("\n".join(lines_fn(size.columns, size.lines)))
        return
    holder = open(STATE / f"{a.cmd}.lock", "a+")  # one tab of each at a time
    for tries in range(10, -1, -1):
        try:
            acquire(holder, block=False)
            break
        except OSError:
            if not tries:
                return
            time.sleep(0.5)
    sys.stdout.write("\033[?25l")  # no cursor
    last, me = None, Path(__file__).resolve()
    code = me.stat().st_mtime
    while True:
        try:  # an install replaced this file: restart on the new code, or the tab keeps drawing with the old
            if me.stat().st_mtime != code:
                time.sleep(1)  # let the copy finish
                holder.close()
                os.execv(sys.executable, [sys.executable, _rc_entry(), *sys.argv[1:]])
        except OSError:
            pass
        if a.parent and not pid_alive(a.parent):
            return  # the router this tab belongs to has exited
        size = shutil.get_terminal_size()
        try:
            lines = lines_fn(size.columns, size.lines)
        except Exception as exc:  # keep the tab alive through a half-written file
            lines = [f"{name.upper()}: could not read the list ({exc})"]
        if (lines, size) != last:
            sys.stdout.write(f"\033]0;{title_fn(lines)}\007\033[H\033[2J\033[3J" + "\n".join(lines))  # OSC 0: the tab's title
            sys.stdout.flush()
            last = (lines, size)
        time.sleep(2)


REPORT_MARKER_RE = re.compile(
    r"(?:^|\s)(?:#{1,6}\s*(?:Waiting on the operator|What was asked|What was done|Evidence)\b"
    r"|agy\s*\([^\n]*\)\s*is waiting on you\b)",
    re.I | re.M,
)
WAITING_HDR_RE = re.compile(
    r"^\s*(?:#{1,6}\s+|\d+[.)]\s+|[-*•]\s+)?(?:\*\*)?\s*Waiting on the operator\s*(?:\*\*)?:?(?:\s+(.*))?$",
    re.I,
)
STOP_HDR_RE = re.compile(
    r"^\s*(?:#{1,6}\s+(?!(?:Choices|Options|Decision|Default|Next|What happens next|What I will do)\b)"
    r"|(?:\d+[.)]\s+)?(?:\*\*)?\s*(?:What was asked|What was done|Evidence|Summary|Verification|"
    r"Context|Background|Audit findings|Details)\s*(?:\*\*)?:?\s*$)",
    re.I,
)
HR_RE = re.compile(r"^\s*[-*_]{3,}\s*$")
BOILERPLATE_LINE_RE = re.compile(
    r"^\s*(?:#{1,6}\s*[🔴🟠🟡🟢🔵⚪❌✅]|(?:\*\*)?(?:You asked|You said|Instruction)\s*(?:\*\*)?:)",
    re.I,
)


def looks_like_full_report(text):
    return bool(REPORT_MARKER_RE.search(str(text or "")))


def _clean_q_line(line):
    s = str(line or "").strip()
    if not s or HR_RE.match(s):
        return ""
    s = re.sub(r"\[([^\]]+)\]\((?:file|https?)://[^)]+\)", r"\1", s)
    s = re.sub(r"🟢+", "", s)
    s = re.sub(r"\*\*|__|`|~~", "", s)
    s = re.sub(r"^#{1,6}\s+", "", s)
    s = " ".join(s.split())
    s = re.sub(r"^(?:[-*•]\s+)?(?:Decision needed|Action needed)\s*:\s*", "", s, flags=re.I)
    s = re.sub(r"^(?:[-*•]\s+)?(?:What I will do once you answer|What happens next)\s*:\s*", "Next: ", s, flags=re.I)
    s = s.strip()
    return "" if re.fullmatch(r"[-*•:]+", s) else s


def _clip_q_line(line, limit=180):
    if len(line) <= limit:
        return line
    m = re.match(r"^(.{40,}?(?<!\b\d)[.!?])(?:\s+|$)", line[:limit + 1])
    if m:
        return m.group(1).strip()
    return line[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def extract_operator_question(raw_text, max_chars=750, run_dir=None):
    """extract a short, clean, multi-line operator question from an agy report.
    Returns (text, options, default). Keeps only 'Waiting on the operator' (or the core
    question/choices/default), strips You asked / What was asked / What was done / Evidence
    and noisy markdown, preserves line breaks, and enforces a tight readable cap."""
    s = str(raw_text or "").replace("\r\n", "\n").strip()
    if not s:
        return "", "", ""
    s = re.sub(r"^agy\s*\([^\n]*\)\s*is waiting on you\s*\([^\n]*\)\.\s*agy's words:\s*", "", s, flags=re.I).strip()
    s = re.sub(r"[ \t]+(#{1,6}\s*(?:Waiting on the operator|What was asked|What was done|Evidence|Summary|Verification)\b)",
               r"\n\1", s, flags=re.I)
    s = re.sub(r"[ \t]+---+[ \t]+(?=#)", "\n---\n", s)
    raw_lines = s.splitlines()

    start_idx, inline_first = None, ""
    for idx, ln in enumerate(raw_lines):
        m = WAITING_HDR_RE.match(ln)
        if m:
            start_idx, inline_first = idx, (m.group(1) or "").strip()
            break

    section = []
    if start_idx is not None:
        if inline_first:
            section.append(inline_first)
        for ln in raw_lines[start_idx + 1:]:
            if STOP_HDR_RE.match(ln):
                break
            if HR_RE.match(ln):
                if any(x.strip() for x in section):
                    break
                continue
            section.append(ln)
    else:
        non_verdict, verdict_only = [], []
        for ln in raw_lines:
            if STOP_HDR_RE.match(ln):
                if non_verdict:
                    break
                continue
            if HR_RE.match(ln):
                if non_verdict:
                    break
                continue
            if BOILERPLATE_LINE_RE.match(ln):
                continue
            if "🟢" in ln:
                verdict_only.append(ln)
                continue
            if ln.strip():
                non_verdict.append(ln)
        section = non_verdict or verdict_only

    # If a legacy flattened item compressed the whole waiting block onto one line, recover bullet breaks
    if len(section) == 1 and len(section[0]) > 200:
        expanded = re.sub(
            r"\s+(?=(?:[-*•]\s+\*\*|\d+[.)]\s+(?:\*\*|[A-Z])|-\s+(?:Reply|Or)\b|\*\*(?:Choices|Options|What I will do|Default)\*\*))",
            "\n", section[0], flags=re.I,
        )
        section = expanded.splitlines()

    cleaned, options_val, default_val = [], "", ""
    for ln in section:
        c = _clean_q_line(ln)
        if not c:
            continue
        md = re.match(r"^(?:[-*•]\s+)?Default\s*:\s*(.+)$", c, re.I)
        if md and len(md.group(1).strip()) <= 80 and not default_val:
            default_val = md.group(1).strip().rstrip(".")
            continue
        mo = re.match(r"^(?:[-*•]\s+)?Options\s*:\s*(.+)$", c, re.I)
        if mo and re.search(r"(?:^|\s)[A-Z]\)\s", mo.group(1)) and not options_val:
            options_val = mo.group(1).strip()
            continue
        cleaned.append(c)

    body = []
    for idx, c in enumerate(cleaned):
        nxt = cleaned[idx + 1] if idx + 1 < len(cleaned) else ""
        if re.fullmatch(r"(?:[-*•]\s+)?(?:Choices|Options)\s*:?", c, re.I) and re.match(r"(\d+[.)]|[A-Z]\)|[-*•])\s", nxt):
            continue
        body.append(c)

    if not body:
        fallback = _clean_q_line(s)
        body = [fallback[:max_chars]] if fallback else []

    joined = "\n".join(body)
    if len(joined) > max_chars or len(body) > 10:
        short = [_clip_q_line(ln, 160) for ln in body]
        is_choice = lambda x: bool(re.match(r"(?:[-*•]\s+)?(?:\d+[.)]|[A-Z]\))\s", x))
        first_choice = next((i for i, x in enumerate(short) if is_choice(x)), None)
        if len("\n".join(short)) > max_chars and first_choice is not None and first_choice > 1:
            # Drop bulky middle background/inventory lines before the choices while keeping question + choices + tail
            short = [short[0]] + short[first_choice:]
        note = f"Full report: {Path(run_dir) / 'final-report.md'}" if run_dir else ""
        budget = max(200, max_chars - (len(note) + 1 if note else 0))
        out, used = [], 0
        for ln in short[:9]:
            need = len(ln) + (1 if out else 0)
            if used + need <= budget:
                out.append(ln)
                used += need
            else:
                rem = budget - used - (1 if out else 0)
                if rem >= 40:
                    out.append(_clip_q_line(ln, rem))
                break
        if note:
            out.append(note)
        body = out

    return "\n".join(body).strip(), options_val, default_val


def question_parts(item, with_default=False):
    """a question as clean lines (question, each choice on its own line) and options.
    Legacy or verbose full reports stored in item['text'] are simplified automatically."""
    flat = lambda t: " ".join(str(t).split())
    raw_text = str(item.get("text") or "")
    extra_opts, extra_def = "", ""
    if item.get("kind") in ("NEEDS_INPUT", "BLOCKED") and looks_like_full_report(raw_text):
        raw_text, extra_opts, extra_def = extract_operator_question(raw_text, run_dir=item.get("run_dir") or None)
    lines, blank = [], False
    for raw_l in raw_text.splitlines():
        l = flat(raw_l)
        if not l:
            blank = True
            continue
        is_item = bool(re.match(r"(\d+[.)]|[A-Z]\)|[-*•])\s", l))
        prev_item = bool(lines and re.match(r"(\d+[.)]|[A-Z]\)|[-*•])\s", lines[-1]))
        if (lines and not blank and not prev_item and not is_item
                and not re.search(r"[.?!:)]$", lines[-1])
                and not re.match(r"(Full report|Default|Options|Next):", l, re.I)):
            lines[-1] += " " + l
        else:
            lines.append(l)
        blank = False
    raw_opts = str(item.get("options") or extra_opts or "").strip()
    opts = [flat(o) for o in re.split(r"\s+(?=[A-Z]\)\s)", raw_opts) if o.strip()]
    return (lines, opts, extra_def) if with_default else (lines, opts)


def cmd_chatline(a):
    """What the router prints in its chat for a new question: concise question, each line/choice on its own line,
    options, default, and the highlighted answer line."""
    item = load(item_file(a.id))
    if not item:
        sys.exit(f"no item {a.id}")
    if item["state"] != "open":
        print(f"CLOSED {item['id']}: {item.get('note') or 'closed'}. Print nothing.")
        return
    lines, opts, q_def = question_parts(item, with_default=True)
    label = task_label(item)
    out = [f"#{item['id']} {worker_mark(item['worker'])}{item['worker']}" + (f" · {label}" if label else "")]
    out += lines
    out += [f"Options: {opts[0]}"] + opts[1:] if opts else []
    def_val = " ".join(str(item["default"] or q_def).split())
    if def_val:
        out.append(f"Default: {def_val}")
    default = f" (default {def_val})" if def_val else ""
    out.append(f"🟢🟢 **Your answer? Type {item['id']}: <answer>{default}** 🟢🟢")
    print("\n\n".join(out))  # a blank line between lines: the chat shows each on a line of its own


def cmd_textfor(a):
    item = load(item_file(a.id))
    if not item:
        sys.exit(f"no item {a.id}")
    conf, worker = cfg(), item["worker"]
    if not texts_on(conf):
        print(f"TEXTS OFF {item['id']}: texts to the operator are switched off (routerctl texts). Send nothing and "
              f"do not mark it.")
        return
    over = conf.get("project_overrides", {}).get(worker_project(worker), {})
    if item["state"] == "closed" and (item.get("resolved") or not item.get("auto_default")):
        print(f"CLOSED {item['id']}: {item.get('note') or 'closed'}. Send nothing.")
        return
    auto = item.get("auto_default") and item["state"] == "closed"
    lines = [f"{router_label(conf)}, item {item['id']}: {worker_mark(worker)}{worker} {KIND_WORDS.get(item['kind'], item['kind'])}."]
    if over.get("text_detail") == "none":
        lines.append("It went with its suggested choice." if auto else "Details stay on the Mac. Open the router window.")
        print("\n".join(lines))
        return
    label = task_label(item)
    if label:
        lines.append(label[:120])
    if item["kind"] in ("NEEDS_INPUT", "BLOCKED"):  # concise multi-line question, each option on its own line
        text, opts, q_def = question_parts(item, with_default=True)
        def_val = item["default"] or q_def
        cap = conf.get("question_max_chars", 1000) if item["kind"] == "NEEDS_INPUT" else conf.get("text_max_chars", 500)
        lines.append("\n".join(text)[:cap])
        if opts:
            lines.append("Options:\n" + "\n".join(opts) + (f"\n(suggested: {def_val})" if def_val else ""))
        elif def_val:
            lines.append(f"(suggested: {def_val})")
    else:
        lines.append(" ".join(item["text"].split())[:conf.get("text_max_chars", 300)])
    if item["options"] and item["kind"] not in ("NEEDS_INPUT", "BLOCKED"):
        lines.append("Options: " + " ".join(item["options"].split())
                     + (f" (suggested: {item['default']})" if item["default"] else ""))
    if item.get("gave_up"):
        lines.append(f"The router already {item['tried']}.")
    if auto:
        lines.append(f"You were away, so it went with {item['default'][:60]}. To change that, reply: tell {worker} <what to do>")
    elif item["kind"] in DIALOG_KINDS or item["kind"] in ("LOGIN", "STARTUP_BLOCKED"):
        if engine_name(conf) == "agy" or item.get("agy_task"):
            lines.append(f"Open {window_label(worker)} on the Mac (or the browser for a sign-in). When done, reply: {item['id']} done")
        else:
            lines.append(f"A text reply cannot do this. Open {window_label(worker)} on the Mac, or the Claude app.")
    else:
        lines.append(f"To answer, reply: {item['id']} <your answer>")
    print("\n".join(lines))


def agy_live_step(run_dir):
    """Short summary of what an agy task is doing right now, read from its run folder (waiting.json / events.jsonl)."""
    if not run_dir or not Path(run_dir).is_dir():
        return ""
    rd = Path(run_dir)
    waiting = load(rd / "waiting.json")
    if waiting and any((load(item_file(i)) or {}).get("state") == "open" for i in waiting.get("items") or []):
        return f"waiting on operator ({waiting.get('why', 'input')}, items {', '.join('#' + str(i) for i in waiting.get('items') or [])})"
    ev_path = rd / "events.jsonl"
    if not ev_path.exists():
        return "starting"
    try:
        with open(ev_path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 65536))
            lines = f.read().decode("utf-8", "replace").splitlines()
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("event") == "agy_log":
            e = ev.get("entry") or {}
            typ = e.get("type")
            if typ == "PLANNER_RESPONSE":
                calls = [c for c in (e.get("tool_calls") or []) if isinstance(c, dict)]
                if calls:
                    c = calls[-1]
                    what = str((c.get("args") or {}).get("toolSummary") or c.get("name") or "step").strip().strip('"')
                    return f"running: {clip(what, 90)}"
                if str(e.get("content") or "").strip():
                    return f"replied: {first_sentence(e['content'], 90)}"
            elif typ == "GENERIC" and e.get("status") == "RUNNING":
                return "background command running"
    return ""


def cmd_status(a):
    conf = cfg()
    eng = engine_name(conf)
    active = [w for w in workers() if w.get("state") != "closed"]
    open_agy = agy_tasks()
    counts = {}
    for w in active:
        counts[w.get("state", "?")] = counts.get(w.get("state", "?"), 0) + 1
    if open_agy:
        agy_running_n = sum(1 for t in open_agy if t.get("state") == "running")
        agy_done_n = len(open_agy) - agy_running_n
        if agy_running_n:
            counts["agy running"] = agy_running_n
        if agy_done_n:
            counts["agy unreported"] = agy_done_n
    summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items())) or "no workers"
    print(f"{summary}. {len(items())} open items. Engine: {eng}. Switch: {conf['automation']}. {is_away()[1]}. "
          f"Texts: {'on' if texts_on(conf) else 'off'}.")
    if watched() and not watch_alive():
        if eng == "agy":
            print("WATCH not running: no `routerctl watch` is running while tasks are open. Start `./bin/routerctl watch --exit-on-event` in the background now.")
        else:
            print("WATCH not running: no `routerctl watch` is running while workers hold tasks. Start MONITOR now.")
    for w in sorted(active, key=lambda x: x.get("spawned", 0)):
        title = worker_title(w)
        task = f"task {w.get('task')}" + (f": {title}" if title else "")
        if len(open_tasks(w)) > 1:
            task = "; ".join(f"task {t}" + (f": {v}" if v else "") for t, v in open_tasks(w).items())
        color = f"{COLORS[w['color']][1]} {w['color']} window" if w.get("color") in COLORS else "no color"
        act = window_activity(w)
        state = w.get("state")
        if act and act["busy"] and state not in ("running", "spawning"):
            state += ", window busy"  # the record is the last report; the window is the truth about now
        elif act and not act["busy"] and state in ("running", "spawning") and act["ended"]:
            state += ", window idle"
        if w.get("window_work"):
            state += ", running work the operator ordered in its window"
        if w.get("kept"):
            state += f", kept open since {est(w['kept'], '%H:%M %Z')}"
        elif (CLOSING / w["name"]).exists():  # waits to close after DONE
            state += (f", closes after DONE once idle {DONE_CLOSE:.0f} s and {OPERATOR_CLOSE:.0f} s after the "
                      f"operator last typed in it")
        print(f"{worker_mark(w['name'])}{w['name']} | {state} | {w.get('automation', '-')} | {color} | "
              f"{model_words(w)} | {task} | {w.get('summary', '')}")
        if act:
            print(f"  Window: {activity_line(w, act, bool(claude_proc(w['name'])))}")
        elif not QUIET:  # no session yet: say whether there is a window at all
            print("  Window: Open, no session yet: its claude process is running and waiting at a startup prompt."
                  if claude_proc(w["name"]) else
                  "  Window: None: no claude process is running for this worker. Nobody can act in it.")
    for t in open_agy:  # agy tasks the router runs itself
        if t.get("state") == "running":
            state = f"running since {est(t['started'], '%H:%M %Z')}" + (", run once more after a hang" if t.get("retries") else "")
        else:
            state = (f"{t.get('state', '?').upper()} at {est(t.get('finished') or time.time(), '%H:%M %Z')}, not told to the "
                     f"operator yet: run ./bin/routerctl agy report {t['task']}")
        if t.get("kept"):
            state += f", kept open since {est(t['kept'], '%H:%M %Z')}"
        mark = f"{COLORS[t['color']][1]} " if t.get("color") in COLORS else ""
        wt = f" (worktree {t['worktree']})" if t.get("worktree") else ""
        by_who = "agy worker" if eng == "agy" else "run by the router, no Claude worker"
        print(f"{mark}agy | {state} | {by_who} | agy model {t.get('agy_model') or 'default'} | "
              f"task {t['task']}: {t.get('title', '')} | folder {t.get('cwd', '')}{wt}")
        win = load(AGY_WINS / f"{t.get('key')}.json") or {}
        runs = agy_key_runs(t.get("key", ""))
        step = agy_live_step(runs[-1]) if runs and t.get("state") == "running" else ""
        h_info = (load(runs[-1] / "health.json") or {}) if runs and t.get("state") == "running" else {}
        h_warn = str(h_info.get("warning") or "").strip() if not (runs and (runs[-1] / "result.json").exists()) else ""
        if not h_warn and t.get("last_stall_detail"):
            h_warn = f"STALL: {t['last_stall_detail']}"
        if not step and h_info.get("child_alive"):
            step = "child command running"
        w_title = agy_console_title(runs[-1] if runs else None, key=t.get("key", ""), task=t["task"],
                                    title=t.get("title", ""), color=t.get("color", ""))
        print(f"  Window: agy's console ({w_title}) "
              f"{'open' if pid_alive(win.get('pid')) and not win.get('closing') else 'closed'}"
              + (f" · {step}" if step else "")
              + (f" · WARNING: {h_warn}" if h_warn else "")
              + (f"; run folder {runs[-1]}" if runs else ""))


def cmd_texts(a):
    """turn every text to the operator on or off. Turning it on texts only items raised from then on."""
    conf = cfg()
    if a.set:
        conf["texts"] = a.set == "on"
        if a.set == "on":
            conf["texts_since"] = time.time()
        save(CONFIG, conf)
    if texts_on(conf):
        print("TEXTS ON: items, escalations, backstops, DONE and confirmations are texted per ROUTER.md")
    else:
        print("TEXTS OFF: no text goes to the operator, of any kind. Desktop alerts and the Questions and Results tabs "
              "stay. Turn back on: ./bin/routerctl texts --set on")
        if a.set == "on" and conf.get("text_channel", "imessage") == "none":
            print("Note: text_channel is currently 'none' in config/router.json, so texting stays off until a channel is configured.")


def cmd_away(a):
    if a.set:
        write(OVERRIDE, a.set)
    away, why = is_away()
    print(f"{'AWAY' if away else 'PRESENT'} {why}")


def agy_last_turn(path):
    """Read the router's latest turn from agy's transcript_full.jsonl:
    (turn_start_epoch, user_text, last_reply, stop_blocked).
    stop_blocked is True if a Stop hook already blocked termination since the latest USER_INPUT.
    If `routerctl answered` recorded an answer after the last non-empty reply, last_reply stays empty so an earlier
    reply from before `answered` cannot satisfy the post-`answered` print check."""
    if not path or not os.path.exists(path):
        return None, "", "", False
    turn_start, user_text, last_reply, stop_blocked, saw_recorded = None, "", "", False, False
    try:
        for r in entries_backward(path):
            typ = r.get("type")
            content = str(r.get("content") or "")
            if typ == "PLANNER_RESPONSE" and not last_reply and not saw_recorded:
                if content.strip():
                    last_reply = content.strip()
            elif typ == "GENERIC" and not last_reply and "RECORDED in the Results tab" in content:
                saw_recorded = True
            elif typ == "SYSTEM_MESSAGE" and "Stop hook blocked termination:" in content:
                stop_blocked = True
            elif typ == "USER_INPUT":
                m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", content, re.S)
                user_text = (m.group(1) if m else content).strip()
                turn_start = iso_time(r.get("created_at")) or time.time()
                break
    except OSError:
        return None, "", "", False
    return turn_start, user_text, last_reply, stop_blocked


def agy_router_stop(data):
    """Antigravity CLI Stop hook for the router session (.agents/hooks.json)."""
    if os.environ.get("ROUTER_ROLE") != "router" and not os.environ.get("ROUTER_HOOK_TEST"):
        print(json.dumps({"decision": "allow"}))
        return
    reason_code = str(data.get("terminationReason") or "")
    if reason_code == "ERROR":
        err = str(data.get("error") or "Turn ended with an API error.")[:400]
        fail_turn("router", err, "api_error")
        print(json.dumps({"decision": "allow"}))
        return
    path = str(data.get("transcriptPath") or "")
    turn_start, user_text, last_msg, stop_blocked = agy_last_turn(path)
    user_text = user_text or str(data.get("lastUserInput") or "").strip()
    try:
        router_recovered({"last_assistant_message": last_msg})
    except Exception as exc:
        daemon_log(f"agy router turn end: could not close failed-turn items: {exc}")
    if re.search(r"(?m)^\s*##\s*🔵\s*ANSWER\b", last_msg):
        kept = load(RESULTS, []) or []
        if not any(r.get("kind") == "ROUTER_ANSWER" and turn_start and r.get("t", 0) >= turn_start - 1 for r in kept):
            record_router_answer(user_text or "(the router did not record the question)", last_msg)
    reasons = []
    if turn_start is not None:
        missing = [r for r in load(RESULTS, []) or [] if r.get("kind") == "ROUTER_ANSWER"
                   and r.get("t", 0) >= turn_start - 1 and not answer_shown(r, last_msg)]
        if missing:
            what = "; ".join(f'"{r["question"]}": {r.get("brief") or brief(r["answer"])}' for r in missing)
            reasons.append(
                f"OPERATOR QUESTION: you recorded an answer with `routerctl answered` in this turn but did not print "
                f"it, so the operator has not seen it. Print it now under `## 🔵 ANSWER` with its `You asked:` line "
                f"and its 🟢🟢 verdict line as your last message. Do not run `answered` again. Recorded: {what}")
        elif user_text and not last_msg.strip() and not user_text.startswith("Run the STARTUP procedure"):
            reasons.append(
                f"OPERATOR QUESTION: the operator wrote (\"{brief(user_text, 160)}\") and your turn is ending with no "
                f"text. Print your answer or a one-line acknowledgement now.")
    live = watched()
    if live and not watch_alive():
        held = "; ".join(f"{w['name']}: {tasks_words(open_tasks(w)) or w.get('state')}" for w in live)
        reasons.append(
            f"WATCH is not running, and these tasks are still open: {held}. Start `./bin/routerctl watch "
            f"--exit-on-event` in the background (run_command with WaitMsBeforeAsync=500, IsDaemon=false) now, "
            f"then end your turn.")
    if reasons and not data.get("continuationActive") and not stop_blocked:
        daemon_log(f"agy router turn end: blocking stop ({len(reasons)} reason(s))")
        print(json.dumps({"decision": "continue", "reason": " Also: ".join(reasons)}))
    else:
        if reasons:
            daemon_log("agy router turn end: already blocked once this turn; allowing stop to prevent loop")
        print(json.dumps({"decision": "allow"}))


def cmd_hook(a):
    kind = a.kind
    if kind == "agy-router-stop":
        try:
            data = json.load(sys.stdin)
        except ValueError:
            data = {}
        return agy_router_stop(data)
    worker = "router" if kind.startswith("router-") else os.environ.get("ROUTER_WORKER")  # the router's own window
    if not worker:
        return
    kind = "failure" if kind == "router-failure" else kind
    if kind == "clear":
        if (STARTUP / worker).exists():
            (STARTUP / worker).unlink(missing_ok=True)
            for i in items():
                if i["worker"] == worker and i["kind"] == "STARTUP_BLOCKED":
                    update_item(i["id"], state="closed", note="window started")
            if (load(WORKERS / f"{worker}.json") or {}).get("state") in ("spawning", "stuck"):
                update_worker(worker, state="running")
        if (DIALOG / worker).exists():
            (DIALOG / worker).unlink(missing_ok=True)
            for i in items():
                if i["worker"] == worker and i["kind"] in DIALOG_KINDS:
                    update_item(i["id"], state="closed", note="dialog cleared")
        return
    try:
        data = json.load(sys.stdin)
    except ValueError:
        data = {}
    if kind == "router-stop":
        try:
            router_recovered(data)
        except Exception as exc:  # the check must never break the router's turn
            daemon_log(f"router turn end: could not close the router's failed-turn items: {exc}")
        router_answer_backstop(data)
        try:
            reply, note = router_reply_check(data)
        except Exception as exc:  # the check must never break the router's turn
            daemon_log(f"router turn end: could not check the reply: {exc}")
            reply, note = None, None
        reasons = [reply] if reply else []
        live = watched()
        if live and not watch_alive() and not data.get("stop_hook_active"):  # no task is left unwatched
            held = "; ".join(f"{w['name']}: {tasks_words(open_tasks(w)) or w.get('state')}" for w in live)
            reasons.append(f"MONITOR is not running, and these workers still hold tasks: {held}. Start the Monitor "
                           f"tool on ./bin/routerctl watch now, with the longest allowed deadline, then end your "
                           f"turn. Print nothing about this to the operator.")
        if reasons:
            print(json.dumps({"decision": "block", "reason": " Also: ".join(reasons)}))
        elif note:
            print(json.dumps({"systemMessage": note}))
        return
    path = str(data.get("transcript_path") or "")
    if worker != "router" and kind != "start" and path and (load(WORKERS / f"{worker}.json") or {}).get("transcript_path") != path:
        update_worker(worker, transcript_path=path)  # where `status` reads what the window is doing
    if kind == "start":
        proc = claude_proc(worker)
        update_worker(worker, state="running", started=time.time(), session_id=data.get("session_id", ""),
                      tty=proc[1] if proc else "", term_sent=0, transcript_path=path)
    elif kind == "reported":
        (REPORTED / worker).touch()
        sent = data.get("tool_input") or {}
        msg = str(sent.get("message", ""))
        state, task = re.search(r"^STATE:\s*([A-Z_]+)", msg, re.M), re.search(r"^TASK:\s*(\d+)", msg, re.M)
        update_worker(worker, reported_at=time.time(),  # the router files the item a little later
                      report_state=state.group(1) if state else "")
        verified = bool(re.search(r"^VERIFIED:\s*\S", msg, re.M))
        resolve_items(worker, state.group(1) if state else "", int(task.group(1)) if task else None, verified)
        left = {}
        if state and state.group(1) == "DONE" and verified:
            fields, rec = report_fields(msg), load(WORKERS / f"{worker}.json") or {}
            t = int(task.group(1)) if task else rec.get("task")
            named = re.match(r"\d+\s*\((.*)\)\s*$", fields.get("TASK", ""))
            record_result({"key": f"done:{worker}:{t}", "kind": "DONE", "worker": worker, "task": t,
                           "title": open_tasks(rec).get(t) or (named.group(1) if named else ""),
                           "result": fields.get("SUMMARY", ""), "verified": fields.get("VERIFIED", ""),
                           "report": msg.strip()})
            left = finish_task(worker, int(task.group(1)) if task else
                               (load(WORKERS / f"{worker}.json") or {}).get("task"))
            if t:  # the daemon reminds the router if it has not filed this result within DONE_GRACE
                update_worker(worker, done_pending={**(rec.get("done_pending") or {}), str(t): time.time()})
        replaces = re.search(r"^REPLACES:\s*(\S.*)$", msg, re.M)
        if state and state.group(1) == "NEEDS_INPUT" and replaces:
            replace_question(worker, replaces.group(1).strip(), int(task.group(1)) if task else None)
        # Any recipient: a worker that cannot reach `router` replies to the router's latest `from` address.
        if re.search(r"^STATE:\s*DONE\b", msg, re.M) and not left:  # another open task keeps the window open
            (DONE / worker).touch()
        else:
            (DONE / worker).unlink(missing_ok=True)
    elif kind == "stop":
        try:
            record_window_turn(worker, data, path)
            track_window_work(worker, data, path)
        except Exception as exc:  # the record must never disturb the worker's turn
            daemon_log(f"turn end {worker}: could not record the operator's window turn: {exc}")
        if (DONE / worker).exists():
            (DONE / worker).unlink(missing_ok=True)
            if (load(WORKERS / f"{worker}.json") or {}).get("kept"):  # the operator keeps this window open
                daemon_log(f"turn end {worker}: DONE, window kept open by the operator; not closing it")
            else:
                (CLOSING / worker).touch()
            return
        # a turn that ends with a task open, no report, and nothing running in the background that would
        # wake the worker is caught here, as it ends. The first time, the worker is sent back to report or carry on;
        # a second such stop files SILENT_STOP at once, which the router retries.
        verdict, jobs = turn_verdict(worker, path)
        if verdict == "waiting" and not data.get("stop_hook_active") and not wait_status_line(last_reply(data, path)):
            # the operator reads this window and cannot tell a long wait from a stall, so a turn that ends
            # waiting on a background job ends with a status line here too. Sent back once; never an item.
            daemon_log(f"turn end {worker}: waiting on a background job with no status line in the window; sent it back")
            print(json.dumps({"decision": "block", "reason": wait_status_reason(worker, jobs)}))
        elif verdict == "silent" and not data.get("stop_hook_active"):
            daemon_log(f"turn end {worker}: no report and "
                       f"{'a CHECK unanswered' if jobs else 'nothing running in the background'}; sent it back to report")
            print(json.dumps({"decision": "block", "reason": silent_reason(worker, jobs)}))
        elif verdict == "silent" and not any(i["worker"] == worker and i["kind"] in DIALOG_KINDS | {"SILENT_STOP"}
                                             for i in items()):
            daemon_log(f"turn end {worker}: ended again with no report; filing SILENT_STOP")
            add_item(worker, "SILENT_STOP", "Worker ended its turn twice without a report, with "
                     + ("a CHECK from the router unanswered." if jobs else
                        "nothing running in the background that would wake it.") + " Caught as the turn ended.")
    elif kind == "idle":
        marker = (REPORTED / worker).exists()
        (REPORTED / worker).unlink(missing_ok=True)
        verdict, _ = turn_verdict(worker, path or transcript_of(load(WORKERS / f"{worker}.json") or {}))
        # With a transcript, the turn itself says whether it reported. A worker waiting on a background job it
        # started is woken by that job, and the daemon sends it a CHECK if it stays idle. A worker with no open task
        # dropped nothing. Without a transcript, as before: a report since the last idle.
        silent = verdict == "silent" or (verdict == "unknown" and not marker)
        if silent and not any(i["worker"] == worker and i["kind"] in DIALOG_KINDS | {"SILENT_STOP"} for i in items()):
            add_item(worker, "SILENT_STOP", "Worker stopped without reporting.")
    elif kind in HOOK_KINDS:
        item_kind, fallback = HOOK_KINDS[kind]
        (DIALOG / worker).touch()
        if not any(i["worker"] == worker and i["kind"] == item_kind for i in items()):
            add_item(worker, item_kind, data.get("message") or fallback)
    elif kind == "failure":
        error = str(data.get("error") or data.get("error_type") or "")
        said = " ".join(str(data.get("last_assistant_message") or data.get("error_details") or "").split())
        text = (f"{error}: {said}" if error and said else error or said or "Turn ended with an API error.")[:400]
        text = schedule_resume(worker, data, text)
        if text:
            fail_turn(worker, text, error)
    elif kind == "end":
        rec = load(WORKERS / f"{worker}.json") or {}
        left, by_router = open_tasks(rec), bool(rec.get("term_sent"))  # term_sent: close-window or a DONE close
        daemon_log(f"session end {worker}: reason {data.get('reason') or 'not given'}, "
                   f"{'stopped by the router' if by_router else 'ended in its own window (not by the router)'}"
                   + (f", open tasks {tasks_words(left)}" if left else ", no open tasks"))
        update_worker(worker, ended=time.time(), end_reason=str(data.get("reason") or ""))
        if left and not by_router and rec.get("state") != "closed":  # the router tells the operator at once
            with lock():
                emit("LOST", {"id": rec.get("task") or 0, "worker": worker, "kind": "WINDOW_CLOSED"}, tasks_words(left))
        mark_closed(worker, keep_closing=True)  # the daemon still has to close the window


def limit_reset(text, now=None):
    """When a usage limit resets, as epoch seconds, from Claude Code's message ("your 5-hour limit resets 5:30pm
    (America/New_York)", or "resets Dec 1, 9am"); 0 if the message names no reset time."""
    m = re.search(r"resets\s+(?:([A-Za-z]{3})[a-z]*\.?\s+(\d{1,2}),?\s+(?:at\s+)?)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)\b"
                  r"(?:\s*\(([\w/+-]+)\))?", text or "", re.I)
    if not m:
        return 0
    try:
        from datetime import datetime, timedelta
        now = now or time.time()
        if m.group(6):
            tz = _tz_for(m.group(6), now)
            if tz is None:
                return 0
            here = datetime.fromtimestamp(now, tz)
        else:
            here = datetime.fromtimestamp(now).astimezone()
        hour = int(m.group(3)) % 12 + (12 if m.group(5).lower() == "pm" else 0)
        at = here.replace(hour=hour, minute=int(m.group(4) or 0), second=0, microsecond=0)
        if m.group(1):
            month = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"].index(
                m.group(1).lower()) + 1
            at = at.replace(month=month, day=int(m.group(2)))
            if at < here - timedelta(days=1):
                at = at.replace(year=at.year + 1)
        elif at < here - timedelta(hours=1):
            at += timedelta(days=1)
        return at.timestamp()
    except Exception:  # an unknown zone or date: no reset time, so the item is texted as any other
        return 0


def fail_turn(worker, text, cause=""):
    """Today's handling of a failed turn: a FAILED item, which the router retries. The router's own window has no
    worker record, so its item only alerts the operator.
    while a FAILED item for the same worker and cause (the error kind, such as rate_limit) is open, a new
    failure adds to it, a count and the last time, and files nothing and wakes nobody. On 2026-11-26 each failed
    router turn filed an item, the item woke the router, its next turn failed on the same limit, and 121 items and
    122 texts followed."""
    if worker != "router":
        update_worker(worker, state="failed")
    cause, now = cause or "api_error", time.time()
    resets = limit_reset(text, now)
    with lock():
        same = [i for i in items() if i["worker"] == worker and i["kind"] == "FAILED" and i.get("cause") == cause]
        if same:
            item = same[-1]
            item.update(count=item.get("count", 1) + 1, last_failed=now, text=text)
            if resets and resets > item.get("resets_at", 0) + 60:
                if item.get("texted") and now >= item.get("resets_at", 0):  # a new limit window: texted once more
                    item.update(texted=False, texted_by="", backstop_capped=False)
                item["resets_at"] = resets
            save(ITEMS / f"{item['id']}.json", item)
    if same:
        daemon_log(f"item {item['id']} ({worker} FAILED, {cause}): failed again, {item['count']} times since "
                   f"{clock(item['created'])}; added to the open item, no new item")
        return item
    return add_item(worker, "FAILED", text, cause=cause, count=1, last_failed=now,
                    **({"resets_at": resets} if resets else {}))


def router_recovered(data):
    """a router turn that ends normally closes the router's open FAILED items from failed turns (the
    limit reset, or the error cleared). If a text went out about one, the daemon sends one short text that the
    router is back."""
    hit = [i for i in items() if i["worker"] == "router" and i["kind"] == "FAILED" and i.get("cause")]
    said = " ".join(str(data.get("last_assistant_message") or "").split())
    if not hit or (said and any(said in i["text"] for i in hit)):  # the failed turn's own end is no recovery
        return
    told = []
    for i in hit:
        update_item(i["id"], state="closed", resolved="recovered",
                    note=f"closed by itself: the router's turns work again after {i.get('count', 1)} failed turns")
        daemon_log(f"item {i['id']} (router FAILED, {i['cause']}) closed by itself: a router turn ended normally "
                   f"after {i.get('count', 1)} failed turns")
        if i.get("texted"):
            told.append(i)
    if told:
        with lock():
            st = load(BACKSTOP, {}) or {}
            st["back"] = sorted(set(st.get("back", [])) | {i["id"] for i in told})
            st["back_failures"] = st.get("back_failures", 0) + sum(i.get("count", 1) for i in told)
            save(BACKSTOP, st)


def eastern_zone(t):
    """US Eastern time without a time zone database. Windows Python has none unless the tzdata package is
    installed, so zoneinfo cannot find America/New_York there. DST: second Sunday of March 2:00 to first Sunday of
    November 2:00 local time, the US rule since 2007."""
    from datetime import datetime, timedelta, timezone
    year = datetime.fromtimestamp(t, timezone.utc).year

    def sunday(month, nth):
        first = datetime(year, month, 1)
        return first + timedelta(days=(6 - first.weekday()) % 7 + 7 * (nth - 1))
    start = (sunday(3, 2) + timedelta(hours=2 + 5)).replace(tzinfo=timezone.utc)
    end = (sunday(11, 1) + timedelta(hours=2 + 4)).replace(tzinfo=timezone.utc)
    dst = start <= datetime.fromtimestamp(t, timezone.utc) < end
    return timezone(timedelta(hours=-4), "EDT") if dst else timezone(timedelta(hours=-5), "EST")


def _tz_for(name, t):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:
        if name in ("America/New_York", "US/Eastern"):
            return eastern_zone(t)
        if name in ("UTC", "Etc/UTC"):
            from datetime import timezone
            return timezone.utc
        return None


def est(t, fmt="%Y-%m-%d %H:%M:%S %Z"):
    from datetime import datetime
    zone = _tz_for("America/New_York", t) or eastern_zone(t)
    return datetime.fromtimestamp(t, zone).strftime(fmt)


def daemon_log(msg):
    with open(STATE / "daemon.log", "a", encoding="utf-8") as f:
        f.write(f"{est(time.time())} {msg}\n")


def resume_log():
    out = []
    try:
        with open(STATE / "autoresume.jsonl", encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return out


def record_resume(worker, event, **fields):
    with open(STATE / "autoresume.jsonl", "a", encoding="utf-8", newline="\n") as f:
        f.write(json.dumps({"t": time.time(), "worker": worker, "event": event, **fields}) + "\n")


def network_error(data):
    said = f"{data.get('last_assistant_message') or ''} {data.get('error_details') or ''}".lower()
    return any(s.lower() in said for s in NETWORK_ERRORS)


def schedule_resume(worker, data, text):
    """A dropped connection: start the background resume and return None. Anything else, or a window that already
    had AUTO_RESUMES automatic resumes in AUTO_WINDOW seconds: return the text for a FAILED item."""
    if not network_error(data):
        return text
    now = time.time()
    with lock():
        recent = [r for r in resume_log() if r["worker"] == worker and r["event"] == "scheduled"
                  and now - r["t"] < AUTO_WINDOW]
        if len(recent) >= AUTO_RESUMES:
            record_resume(worker, "capped", error=text)
            daemon_log(f"auto-resume {worker}: network error again after {len(recent)} automatic resumes in "
                       f"{AUTO_WINDOW // 60} minutes. Filing a FAILED item: {text}")
            return (f"Network error again after {len(recent)} automatic resumes in {AUTO_WINDOW // 60} minutes. "
                    f"{text}")
        n = len(recent) + 1
        record_resume(worker, "scheduled", n=n, error=text)
    transcript = str(data.get("transcript_path") or "")
    try:
        offset = os.path.getsize(transcript)
    except OSError:
        offset = -1
    conf = cfg()
    app = conf["router_terminal"] if worker == "router" else conf["worker_terminal"]
    daemon_log(f"auto-resume {worker}: network error ({text}). Typing continue in {AUTO_WAIT:g} s if the session "
               f"is still idle ({n}/{AUTO_RESUMES}).")
    with open(STATE / "daemon.log", "a") as log:
        subprocess.Popen([sys.executable, _rc_entry(), "autoresume", worker, "--transcript",
                          transcript, "--offset", str(offset), "--n", str(n), "--app", app, "--error", text],
                         stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
    return None


def transcript_active(path, offset):
    """True if the session did something after byte offset of its transcript: a prompt, a reply, a queued message.
    The API error entry itself does not count. None if the transcript cannot be read."""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            if f.tell() < offset:
                return True
            f.seek(offset)
            tail = f.read()
    except (OSError, ValueError):
        return None
    for line in tail.split(b"\n"):
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if isinstance(entry, dict) and entry.get("type") in ACTIVITY and not entry.get("isApiErrorMessage"):
            return True
    return False


# What a worker's window is doing, read live from its session transcript. The operator also types straight into
# worker windows, and the router sends nothing for that work, so the router's records alone cannot say what a
# window is doing. `status` reads it from here instead, so it is never a guess and needs no reply from the worker.
CLAUDE_PROJECTS = Path(os.environ.get("ROUTER_CLAUDE_PROJECTS") or Path.home() / ".claude" / "projects")
FIRST_PROMPT = "Start the ASSIGNED TASK in your system prompt."  # the launcher's first prompt: the router's task
SCAN_LIMIT = 64_000_000  # bytes read back from the end of a transcript at most


def transcript_of(w):
    """The worker's session transcript: the path its hooks last gave, else the file named for its session id."""
    path = w.get("transcript_path", "")
    if path and os.path.exists(path):
        return path
    sid = w.get("session_id", "")
    hits = sorted(CLAUDE_PROJECTS.glob(f"*/{sid}.jsonl"), key=lambda p: p.stat().st_mtime) if sid else []
    return str(hits[-1]) if hits else ""


def entries_backward(path, limit=SCAN_LIMIT, chunk=1_000_000):
    """The transcript's entries, newest first, read back from the end in chunks: a long session is not read whole."""
    with open(path, "rb") as f:
        f.seek(0, 2)
        end = pos = f.tell()
        carry = b""
        while pos > 0 and end - pos < limit:
            step = min(chunk, pos)
            pos -= step
            f.seek(pos)
            lines = (f.read(step) + carry).split(b"\n")
            carry = lines.pop(0) if pos > 0 else b""
            for line in reversed(lines):
                if line.strip():
                    try:
                        entry = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(entry, dict):
                        yield entry


def entry_time(r):
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(r.get("timestamp", "")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def prompt_of(r, resumes=()):
    """Who sent a transcript entry that gives the session something to work on, and its text, or None.
    "operator": typed in the window. A worker's own launch prompt and a `continue` the StopFailure hook typed look
    typed too, so they count as "router" and "resume". Another session's message counts as that session's name.
    "job": a background job or monitor notice. "interrupt": the operator pressed Esc."""
    origin = {}
    if r.get("type") == "user" and not r.get("isCompactSummary"):
        content = (r.get("message") or {}).get("content")
        if isinstance(content, list):
            if any(isinstance(x, dict) and x.get("type") == "tool_result" for x in content):
                return None
            content = " ".join(x.get("text", "") for x in content if isinstance(x, dict) and x.get("type") == "text")
        origin = r.get("origin") or {}
    elif r.get("type") == "attachment" and (r.get("attachment") or {}).get("type") == "queued_command":
        content, origin = r["attachment"].get("prompt"), r["attachment"].get("origin") or {}  # taken mid-turn
    else:
        return None
    content, kind = str(content or "").strip(), origin.get("kind", "")
    peer = re.search(r'<cross-session-message[^>]*from-name="([^"]+)"[^>]*>(.*?)(?:</cross-session-message>|$)', content, re.S)
    if kind == "peer" or peer:
        return origin.get("name") or (peer.group(1) if peer else "another session"), (peer.group(2) if peer else content).strip()
    if kind == "task-notification" or content.startswith(("<task-notification", "<system-reminder")):
        return "job", content
    if content.startswith("[Request interrupted by user"):
        return "interrupt", content
    if kind != "human" and r.get("promptSource") not in ("typed", "queued"):
        return None
    if content.startswith(FIRST_PROMPT):
        return "router", content
    if content.lower() == "continue" and any(abs(t - entry_time(r)) < 120 for t in resumes):
        return "resume", content
    return "operator", content


def window_activity(w):
    """What the worker's window is doing now, from its transcript, or None if it cannot be read. Keys:
    busy (a turn is in progress), since (when that turn started), by and words and at (the latest instruction that
    is not a background job: "operator" for words typed in the window, else the session that sent it, and when),
    step and step_t and pending (the latest step in words; pending: a tool call still running), ended and end
    (when and how the last turn ended: finished, error, or interrupted) and result (the opening of its last reply)."""
    path = transcript_of(w)
    if not path:
        return None
    resumes = [x["t"] for x in resume_log() if x.get("worker") == w.get("name") and x.get("event") == "typed"]
    act = {"busy": False, "since": None, "start_by": "", "by": "", "words": "", "at": None, "step": "", "step_t": None,
           "pending": False, "ended": None, "end": "", "result": "", "transcript": path}
    seen, done, answered, start = False, False, set(), None  # seen: activity newer than the entry being read
    try:
        for r in entries_backward(path):
            t, kind = r.get("type"), r.get("subtype")
            if t == "system" and kind == "turn_duration":
                if not seen:  # the latest turn ended here
                    act.update(ended=entry_time(r), end="finished")
                    continue
                done = True  # the turn before the latest one ended here: the latest turn started after it
            p = prompt_of(r, resumes)
            if p and p[0] == "interrupt":
                if not seen:
                    act.update(ended=entry_time(r), end="interrupted")
                    seen = True
                else:
                    done = True
                continue
            if p and not done:
                start, act["start_by"] = entry_time(r), p[0]
            if p and p[0] not in ("job", "resume") and not act["by"]:
                act.update(by=p[0], words=p[1], at=entry_time(r))
            work = bool(p) or t == "assistant"  # not a slash command's or a compaction's entries
            if t == "user":
                content = (r.get("message") or {}).get("content")
                for x in content if isinstance(content, list) else []:
                    if isinstance(x, dict) and x.get("type") == "tool_result":
                        answered.add(x.get("tool_use_id"))
                        work = True
            if t == "assistant":
                if r.get("isApiErrorMessage") and not seen:
                    act.update(ended=entry_time(r), end="error", result=assistant_text(r))
                for x in reversed((r.get("message") or {}).get("content") or []):  # its last block is the newest
                    if not isinstance(x, dict) or act["step"]:
                        continue
                    if x.get("type") == "tool_use":
                        act.update(step=tool_words(x), step_t=entry_time(r), pending=x.get("id") not in answered)
                    elif x.get("type") == "text" and x.get("text", "").strip():
                        act.update(step=first_sentence(x["text"]), step_t=entry_time(r))
                if act["end"] == "finished" and not act["result"] and assistant_text(r):
                    act["result"] = first_sentence(assistant_text(r), 200)
            seen = seen or work
            if done and act["by"]:
                break
    except OSError:
        return None
    act["busy"] = seen and not act["end"]
    act["since"] = start
    return act


def assistant_text(r):
    return " ".join(x.get("text", "") for x in (r.get("message") or {}).get("content") or []
                    if isinstance(x, dict) and x.get("type") == "text").strip()


def first_sentence(text, limit=120):
    """The opening of a message in plain words: its first sentence or line, without Markdown marks, cut at a word."""
    lines = [re.sub(r"[*`#>|🟢]+", "", line).strip() for line in str(text).splitlines()]
    lines = [line for line in lines if line and not re.fullmatch(r"[-=_ ]*", line)
             and not re.fullmatch(r"[^\w]*[A-Z][A-Z ]+", line)]  # label lines such as "🔵 ANSWER"
    if len(lines) > 1 and re.match(r"(You asked|You said|Instruction)\b", lines[0]):
        lines = lines[1:]  # a restatement of the question comes before the answer
    flat = " ".join(lines)
    m = re.match(r"(.+?[.!?])(\s|$)", flat)
    return clip(m.group(1) if m else flat, limit)


def clip(text, limit):
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def clip_head_tail(text, limit=240):
    """Compact single-line preview keeping both the start and the ending pipe/filter of long commands."""
    text = " ".join(str(text).split())
    if len(text) <= limit:
        return text
    head = max(40, (limit - 5) // 2)
    tail = max(40, limit - 5 - head)
    return text[:head].rstrip() + " ... " + text[-tail:].lstrip()


def tool_words(x):
    """A tool call in a few words: its own description when it has one (Bash does), else the tool and its target."""
    name, args = x.get("name", "tool"), x.get("input") or {}
    what = (args.get("description") or args.get("action_summary") or Path(str(args.get("file_path") or "")).name
            or args.get("url") or "")
    if not what and name == "SendMessage":
        what = f"message to {args.get('to', '')}"
    name = re.sub(r"^mcp__([^_]+(?:_[^_]+)*?)__", lambda m: m.group(1).replace("_", " ") + " ", name)
    return clip(f"{name}: {what}" if what else name, 120)


def ago(t, now=None):
    m = int(((now or time.time()) - t) // 60)
    return "under a minute" if m < 1 else f"{m} min" if m < 60 else f"{m // 60} h {m % 60} min"


def who_words(by):
    return ("what the operator typed in its window" if by == "operator" else "the router's message" if by == "router"
            else f"a message from {by}")


def activity_line(w, act, alive):
    """The worker window's live state in plain words, for `status`."""
    hm = lambda t: est(t, "%H:%M %Z")
    said = f' at {hm(act["at"])}: "{clip(act["words"], 90)}"' if act["by"] else ""
    who = who_words(act["by"])
    if act["by"] == "router" and act["words"].startswith(FIRST_PROMPT):  # its launch: name the task, not the prompt
        who, said = "the task it was started with", f" at {hm(act['at'])}" + (
            f", {task_ref(w.get('task'), worker_title(w))}" if w.get("task") else "")
    if act["busy"] and not alive:
        return f"Stopped: its window closed while working on {who}{said}."
    if act["busy"]:
        since = act["since"] or act["at"]
        line = f"Working now, since {hm(since)} ({ago(since)}), on {who}{said}." if act["by"] else \
            f"Working now, since {hm(since)} ({ago(since)}), on a background job's result." if since else "Working now."
        if act["by"] and act["start_by"] in ("job", "resume") and since and act["at"] and since > act["at"]:
            line = (f"Working now, since {hm(since)} ({ago(since)}), woken by "
                    f"{'a background job it started' if act['start_by'] == 'job' else 'an automatic resume'}; "
                    f"the latest instruction before that was {who}{said}.")
        if act["step"]:
            line += (f" In a step since {hm(act['step_t'])} ({ago(act['step_t'])}), still running: {act['step']}"
                     if act["pending"] else f" Latest step {hm(act['step_t'])}: {act['step']}")
        return line
    if not act["ended"]:
        return "Idle: no turn recorded yet."
    how = {"finished": "finished", "error": "stopped on an API error", "interrupted": "was stopped with Esc"}[act["end"]]
    head = f"Idle since {hm(act['ended'])} ({ago(act['ended'])} ago)."
    result = f": {act['result']}" if act["result"] else "."
    since = act["since"]
    if act["by"] and act["start_by"] in ("job", "resume") and since and act["at"] and since > act["at"]:
        woke = "a background job it started" if act["start_by"] == "job" else "an automatic resume"
        return f"{head} Its last turn, woken by {woke}, {how}{result} The latest instruction before it was {who}{said}."
    return f"{head} Its last turn, on {who}{said}, {how}{result}" if act["by"] else f"{head} Its last turn {how}{result}"


JOB_START = re.compile(r"Command running in background with ID: (\w+)|moved to the background \(ID: (\w+)\)"
                       r"|Monitor started \(task (\w+)|Async agent launched successfully[\s\S]*?agentId: (\w+)")
JOB_END = re.compile(r"<task-notification>\s*<task-id>(\w+)</task-id>"
                     r"(?=(?:(?!</task-notification>)[\s\S])*?(?:<status>\w+</status>|\[Monitor expired))"
                     r"|Successfully stopped task: (\w+)")
JOB_HINTS = (b"in background with ID", b"moved to the background", b"Monitor started", b"Async agent launched",
             b"task-notification", b"Successfully stopped task", b"run_in_background", b'"Monitor"', b'"Agent"')


def texts_of(r):
    """The text a transcript entry carries as tool results, prompts, or queued notices; not what the model wrote."""
    if r.get("type") == "queue-operation":
        return [str(r.get("content") or "")]
    if r.get("type") == "attachment":
        return [str((r.get("attachment") or {}).get("prompt") or "")]
    if r.get("type") != "user":
        return []
    content = (r.get("message") or {}).get("content")
    out = []
    for x in content if isinstance(content, list) else [content]:
        if isinstance(x, str):
            out.append(x)
        elif isinstance(x, dict):
            c = x.get("content") if x.get("type") == "tool_result" else x.get("text")
            out.extend([c] if isinstance(c, str) else
                       [y.get("text", "") for y in c or [] if isinstance(y, dict)] if isinstance(c, list) else [])
    return out


def background_jobs(path, since=0):
    """The background jobs the session started that have not ended, as {id: words}: Bash commands run in the
    background, Monitors, and background agents. A job ends with its task notification (completed, failed, killed,
    stopped, or a Monitor's expiry) or a TaskStop. Claude Code wakes the session when one of them ends. since: the
    start of the window's claude process; a job started before it died with the process that ran it."""
    started, ended, words = {}, set(), {}
    try:
        with open(path, "rb") as f:
            for line in f:
                if not any(h in line for h in JOB_HINTS):
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(r, dict):
                    continue
                if r.get("type") == "assistant":
                    for x in (r.get("message") or {}).get("content") or []:
                        if isinstance(x, dict) and x.get("type") == "tool_use":
                            args = x.get("input") or {}
                            words[x.get("id")] = (tool_words(x) if args.get("description") or not args.get("command")
                                                  else clip(f"{x.get('name')}: {args['command']}", 100))
                    continue
                content = (r.get("message") or {}).get("content") if r.get("type") == "user" else None
                uses = {x.get("tool_use_id") for x in content if isinstance(x, dict)} if isinstance(content, list) else set()
                for text in texts_of(r):
                    for m in JOB_START.finditer(text):
                        jid = next(g for g in m.groups() if g)
                        if since and 0 < entry_time(r) < since:
                            ended.add(jid)
                            continue
                        started.setdefault(jid, next((words[u] for u in uses if u in words), f"background job {jid}"))
                    for m in JOB_END.finditer(text):
                        ended.add(m.group(1) or m.group(2))
    except OSError:
        return {}
    return {j: w for j, w in started.items() if j not in ended}


def turn_verdict(worker, path):
    """Why the worker's latest turn ended, for the Stop and idle hooks and the daemon's idle check. One of:
    none (no open task), unknown (no transcript to read), reported (it sent a report in that turn), operator (the
    operator typed that turn in the window, or pressed Esc), item (an open item already waits on the operator or
    the router), asked (its latest report asks the operator and no new instruction came since), waiting (a
    background job it started will wake it), or silent (nothing will bring the task back). Returns (verdict, jobs).
    A turn a background job woke is not the operator's even when the operator's words came before it, and a turn on
    the router's CHECK needs a report even while background jobs run."""
    rec = load(WORKERS / f"{worker}.json") or {}
    if not open_tasks(rec):
        return "none", {}
    act = window_activity({**rec, "name": worker, "transcript_path": path}) if path and os.path.exists(path) else None
    if not act:
        return "unknown", {}
    since = act["since"] or act["at"] or 0
    if since and rec.get("reported_at", 0) >= since - 1:
        return "reported", {}
    # words the operator typed during this turn, even one a job woke, make it the operator's: the worker
    # ends it with its answer as the final message, the only one the focus view shows, and a short job wakes it.
    if act["end"] == "interrupted" or (act["by"] == "operator" and (act["start_by"] != "job"
                                                                    or (act["at"] or 0) > (act["since"] or 0))):
        return "operator", {}
    if any(i["worker"] == worker and i["kind"] != "SILENT_STOP" for i in items()):
        return "item", {}
    if (rec.get("report_state") in ("NEEDS_INPUT", "BLOCKED", "LOGIN")
            and rec.get("reported_at", 0) >= (act["at"] or 0) - 1):
        return "asked", {}
    jobs = background_jobs(path)
    check = act["by"] == "router" and act["words"].startswith("CHECK") and (act["at"] or 0) >= since - 1
    return ("waiting" if jobs and not check else "silent"), jobs


def silent_reason(worker, jobs):
    rec = load(WORKERS / f"{worker}.json") or {}
    held = tasks_words(open_tasks(rec))
    why = ("this turn answered the router's CHECK, which needs a report" if jobs else
           "nothing is running in the background that would wake you, so nothing brings the task back")
    return (f"ROUTER: you hold {held}, and this turn is ending with no report to `router`: {why}. Do one of these "
            f"now. If you have the result the task asks for, send its report (DONE, or UPDATE where the task says "
            f"UPDATE) without waiting for extras. If you need the operator, send NEEDS_INPUT, BLOCKED, or LOGIN. If "
            f"you are waiting on something, send UPDATE saying what you wait for and the time you will report by, "
            f"and keep a background job with a time limit running that wakes you. Otherwise keep working. If you "
            f"end the turn again without one of these, the router is alerted.")


WAIT_FOR = re.compile(r"\bwaiting\s+(?:for|on)\b", re.I)
WAIT_BY = re.compile(r"\b(?:report|check)\w*\b[^\n]*?\bby\s+~?\d{1,2}:\d{2}\s*(?:[AP]M\s*)?(?:EST|EDT)\b", re.I)


def wait_status_line(text):
    """True when the turn's last reply tells the operator, in this window, what it waits for and the time in EST it
    will report or check by: `Waiting for <what>. I will report by <HH:MM> EST.`"""
    return bool(text and WAIT_FOR.search(text) and WAIT_BY.search(text))


def last_reply(data, path):
    """The text of the turn's last reply: the Stop hook's own field, else the newest assistant text in the transcript."""
    said = str(data.get("last_assistant_message") or "")
    if said.strip() or not path:
        return said
    try:
        for n, r in enumerate(entries_backward(path)):
            if r.get("type") == "system" and r.get("subtype") == "turn_duration" and n:
                return ""  # the turn before this one ended here: this turn said nothing
            if r.get("type") == "assistant" and assistant_text(r):
                return assistant_text(r)
    except OSError:
        pass
    return ""


def wait_status_reason(worker, jobs):
    held = tasks_words(open_tasks(load(WORKERS / f"{worker}.json") or {}))
    running = "; ".join(list(jobs.values())[:3]) or "a background job"
    return (f"ROUTER: you hold {held} and are ending this turn to wait on {running}. The operator reads this window "
            f"and cannot tell a wait from a stall. End the turn with a short status line here, as your last "
            f"message: `## ⚪ STATUS` and then `Waiting for <what>. I will report by <HH:MM> EST.` (the time from "
            f"`TZ=America/New_York date`). Send the router an UPDATE as well if this wait is longer than a few minutes "
            f"and you have not sent one. Then end the turn.")


def nudge_text(w, act, jobs, now=None):
    now = now or time.time()
    hm = lambda t: est(t, "%H:%M %Z")
    held = tasks_words(open_tasks(w))
    last = f"since your last report at {hm(w['reported_at'])}" if w.get("reported_at") else "since the task started"
    running = (f"Still running in the background: {'; '.join(list(jobs.values())[:4])}." if jobs else
               "Nothing is running in the background, so nothing will wake you.")
    return (f"CHECK {held}: your window has been idle for {ago(act['ended'], now)} (since {hm(act['ended'])}) while "
            f"you hold this task, with no report {last}. {running} Report the moment you have the result the task "
            f"asks for, and do not wait for extras. Now, in this turn: if you have that result, send the report "
            f"(DONE, or UPDATE where the task says UPDATE). If you need the operator, send NEEDS_INPUT, BLOCKED, or "
            f"LOGIN. If you are still waiting on something, check it now, then send UPDATE saying what you wait for "
            f"and the time you will report by, with a background job that has a time limit to wake you, and end the "
            f"turn with the same status line in your window (`Waiting for <what>. I will report by <HH:MM> EST.`); "
            f"if the wait is stuck, change the approach. This turn must end with a report.")


_activity = {}  # worker -> ((transcript, size), window_activity) for the daemon's idle check


def nudge_due(w, now=None):
    """(act, jobs) when the worker is idle with a task open, no report in its last turn and none in IDLE_NUDGE
    seconds, nothing open for it in the queue, and no CHECK for this idle stretch or in NUDGE_GAP seconds; else None."""
    now = now or time.time()
    if (w.get("state") not in WATCHED_STATES or w.get("state") in ("spawning", "stuck") or not open_tasks(w)
            or (CLOSING / w["name"]).exists() or now - w.get("reported_at", 0) < IDLE_NUDGE
            or now - w.get("nudged_at", 0) < NUDGE_GAP):
        return None
    path = transcript_of(w)
    try:
        key = (path, os.path.getsize(path)) if path else None
    except OSError:
        key = None
    if not key:
        return None
    if _activity.get(w["name"], (None,))[0] != key:  # read again only when the transcript grew
        _activity[w["name"]] = (key, window_activity({**w, "transcript_path": path}))
    act = _activity[w["name"]][1]
    if (not act or act["busy"] or act["end"] != "finished" or not act["ended"] or now - act["ended"] < IDLE_NUDGE
            or w.get("nudged_turn") == act["ended"]):
        return None
    verdict, jobs = turn_verdict(w["name"], path)
    return (act, jobs) if verdict in ("waiting", "silent") else None


def cmd_nudge(a):
    """The router's half of an idle CHECK: print the message to send the worker, or SKIP if it is no longer due."""
    w = load(WORKERS / f"{a.worker}.json")
    if not w:
        sys.exit(f"no worker {a.worker}")
    path = transcript_of(w)
    act = window_activity({**w, "transcript_path": path}) if path else None
    if not act or act["busy"] or not act["ended"] or act["ended"] != w.get("nudged_turn"):
        print(f"SKIP {a.worker}: its window is working again or ended another turn since the check was raised.")
        return
    if w.get("reported_at", 0) >= w.get("nudged_at", 0) or not open_tasks(w):
        print(f"SKIP {a.worker}: it reported since.")
        return
    jobs = background_jobs(path)
    print(f"SEND {worker_mark(a.worker)}{a.worker}:\n{nudge_text(w, act, jobs)}")


def cmd_autoresume(a):
    """The background half of the StopFailure hook: wait, check the session is still idle, type `continue`."""
    def give_up(reason):
        record_resume(a.worker, "failed", n=a.n, reason=reason)
        daemon_log(f"auto-resume {a.worker} ({a.n}/{AUTO_RESUMES}) failed: {reason}. Filing a FAILED item.")
        fail_turn(a.worker, f"{a.error} Automatic resume failed: {reason}.")

    try:
        time.sleep(AUTO_WAIT)
        if a.offset < 0 or transcript_active(a.transcript, a.offset) is None:
            return give_up("no transcript to check that the session is idle")
        if transcript_active(a.transcript, a.offset):
            record_resume(a.worker, "skipped", n=a.n)
            daemon_log(f"auto-resume {a.worker} ({a.n}/{AUTO_RESUMES}): skipped, the session is already working again.")
            return
        proc = claude_proc(a.worker)
        if not proc or not proc[1]:
            return give_up("its window was not found")
        if QUIET:  # selftest: never type into a real window
            record_resume(a.worker, "test", n=a.n)
            return
        size = os.path.getsize(a.transcript)
        action = 'tell {x} to write text "continue"' if a.app.startswith("iTerm") else 'do script "continue" in t'
        run("osascript", *window_script(a.app, "", "", action), proc[1])
        end = time.time() + 20
        while time.time() < end and not transcript_active(a.transcript, size):
            time.sleep(1)
        if not transcript_active(a.transcript, size):
            return give_up(f"typed continue in {proc[1]}, but the session did not resume")
        record_resume(a.worker, "typed", n=a.n)
        daemon_log(f"auto-resumed {a.worker} after network error ({a.n}/{AUTO_RESUMES}): typed continue in {proc[1]}.")
    except Exception as exc:
        give_up(f"error {exc}")


def mark_closed(worker, keep_closing=False, kinds=DIALOG_KINDS | {"STARTUP_BLOCKED"}, note="session ended"):
    work = (load(WORKERS / f"{worker}.json") or {}).get("window_work")
    rec = update_worker(worker, state="closed", term_sent=0, kept=0, window_work=None)  # no longer kept
    if work:  # work the operator ordered in the window had not ended: the router tells the operator
        daemon_log(f"window work lost {worker}: its window closed before the work the operator ordered in it ended")
        with lock():
            emit("LOST", {"id": rec.get("task") or 0, "worker": worker, "kind": "WINDOW_WORK"},
                 f'the work the operator ordered in its window: "{clip(" ".join(work.get("words", "").split()), 120)}"')
    for d in (REPORTED, DIALOG, STARTUP, DONE) + (() if keep_closing else (CLOSING,)):
        (d / worker).unlink(missing_ok=True)
    closed = [i["id"] for i in items() if i["worker"] == worker and (kinds is None or i["kind"] in kinds)]
    for i in closed:
        update_item(i, state="closed", note=note)
    return closed




def claude_proc(name):
    """(pid, tty) of the worker's live claude process, found by its --name, or None. Looked up fresh each time,
    so a stale or reused pid is never signalled. The worker launcher execs claude, so this is the window's process."""
    code, out = run("ps", "-axww", "-o", "pid=,tty=,command=")
    for line in out.splitlines():
        parts = line.split(None, 3)
        if (len(parts) == 4 and Path(parts[2]).name == "claude" and f" --name {name} " in f" {parts[3]} "
                and parts[0].isdigit()):
            tty = parts[1] if parts[1].startswith("/dev/") else f"/dev/{parts[1]}"
            return int(parts[0]), tty if parts[1] not in ("?", "??") else ""
    return None


def window_script(app, terminal_test, iterm_test, action):
    if app.startswith("iTerm"):
        body = ['tell application "iTerm2"', 'repeat with w in windows', 'try', 'repeat with t in tabs of w',
                'repeat with s in sessions of t', f'if tty of s is (item 1 of argv){iterm_test} then {action.format(x="s")}',
                'end repeat', 'end repeat', 'end try', 'end repeat', 'end tell']
    else:
        body = ['tell application "Terminal"', 'repeat with w in windows', 'try', 'repeat with t in tabs of w',
                f'if tty of t is (item 1 of argv){terminal_test} then {action.format(x="w")}', 'end repeat', 'end try',
                'end repeat', 'end tell']
    return ["-e", "on run argv"] + [x for line in body for x in ("-e", line)] + ["-e", "end run"]


def iterm_close_tab_script():
    """AppleScript lines to close ONLY the worker tab/session on targetTty (never the router's own window or
    other worker tabs). Returns 'closed|<window_id>|<tab_count_before_close>' when closed."""
    body = [
        'set targetTty to item 1 of argv',
        'set routerTty to item 2 of argv',
        'tell application "iTerm2"',
        'set routerWinId to 0',
        'repeat with w in windows',
        'try',
        'repeat with t in tabs of w',
        'repeat with s in sessions of t',
        'if routerTty is not "" and (tty of s) is routerTty then',
        'set routerWinId to id of w',
        'else if routerTty is "" and ((name of s starts with "Questions") or (name of s starts with "Results")) then',
        'set routerWinId to id of w',
        'end if',
        'end repeat',
        'end repeat',
        'end try',
        'end repeat',
        'repeat with w in windows',
        'try',
        'if (id of w) is not routerWinId then',
        'set wid to id of w',
        'set tabCount to count of tabs of w',
        'repeat with t in tabs of w',
        'repeat with s in sessions of t',
        'if (tty of s) is targetTty then',
        'close s',
        'return "closed|" & (wid as text) & "|" & (tabCount as text)',
        'end if',
        'end repeat',
        'end repeat',
        'end if',
        'end try',
        'end repeat',
        'return ""',
        'end tell',
    ]
    return ["-e", "on run argv"] + [x for line in body for x in ("-e", line)] + ["-e", "end run"]


def close_window(tty, app, fresh=True):
    """Close the worker window/tab on tty, only once nothing runs in it any more, since a tty is reused by
    later windows. In iTerm2, closes ONLY that worker's tab/session (never the router's window or sibling tabs),
    and clears state/worker-iterm-window.json when the last tab in the workers window closes."""
    if QUIET or not tty.startswith("/dev/") or (app.startswith("iTerm") and not fresh):
        return
    if app.startswith("iTerm"):
        r_tty = router_iterm_tty()
        if r_tty and tty == r_tty:
            return
        code, out = run("osascript", *iterm_close_tab_script(), tty, r_tty)
        if code == 0 and out.strip().startswith("closed|"):
            parts = out.strip().split("|")
            if len(parts) >= 3 and parts[1].isdigit() and parts[2].isdigit() and int(parts[2]) <= 1:
                with worker_iterm_lock():
                    saved = load(WORKER_ITERM_WINDOW_FILE) or {}
                    if str(saved.get("window_id") or "") == parts[1]:
                        WORKER_ITERM_WINDOW_FILE.unlink(missing_ok=True)
        return
    run("osascript", *window_script(app, " and (count of processes of t) is 0", "", "close {x}"), tty)


def window_open(tty, app):
    return "yes" in run("osascript", *window_script(app, "", "", 'return "yes"'), tty)[1]


def stop_claude(name, w):
    """One step toward ending the worker's claude process: SIGTERM, then SIGKILL after 30 s.
    Returns the tty of its window, and whether the process is gone."""
    proc = claude_proc(name)
    if not proc:
        return w.get("tty", ""), True
    pid, tty = proc
    if tty and tty != w.get("tty"):
        w = update_worker(name, tty=tty)
    sent = w.get("term_sent")
    try:
        if not sent:
            os.kill(pid, signal.SIGTERM)
            update_worker(name, term_sent=time.time())
        elif time.time() - sent > 30:
            os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return tty or w.get("tty", ""), True
    return tty or w.get("tty", ""), False


_closing, _held = {}, {}  # worker -> ((transcript, size), activity, operator typed at); worker -> hold kind logged


def operator_typed_last(w, since):
    """When the operator last typed in the worker's window after time since, or 0."""
    path = transcript_of(w)
    if not path:
        return 0
    resumes = [x["t"] for x in resume_log() if x.get("worker") == w.get("name") and x.get("event") == "typed"]
    try:
        for r in entries_backward(path):
            t = entry_time(r)
            if t and t <= since:
                break
            p = prompt_of(r, resumes)
            if p and p[0] == "operator":
                return t
    except OSError:
        pass
    return 0


def proc_start(pid):
    """When the process started, as epoch seconds, or 0 if ps cannot say."""
    out = run("ps", "-o", "lstart=", "-p", str(pid))[1]
    try:
        return time.mktime(time.strptime(" ".join(out.split()), "%a %b %d %H:%M:%S %Y"))
    except ValueError:
        return 0


def window_reply(path):
    """The last reply of the window's latest turn, read from its transcript, or "" if that turn said nothing."""
    ends = 0
    try:
        for r in entries_backward(path):
            if r.get("type") == "system" and r.get("subtype") == "turn_duration":
                ends += 1
                if ends > 1:  # the turn before the latest one ended here
                    return ""
            elif r.get("type") == "assistant" and assistant_text(r):
                return assistant_text(r)
            elif prompt_of(r):  # the latest turn started here
                return ""
    except OSError:
        pass
    return ""


def wait_until(text, ended):
    """The time a wait status line says the worker will report by (`I will report by 09:15 EST`), as epoch seconds
    at or after the turn that said it; 0 if it names none."""
    m = WAIT_BY.search(text or "")
    t = m and re.search(r"(\d{1,2}):(\d{2})\s*([AP]M)?\s*E[SD]T", m.group(0), re.I)
    if not t:
        return 0
    try:
        from datetime import datetime, timedelta
        base = datetime.fromtimestamp(ended, _tz_for("America/New_York", ended) or eastern_zone(ended))
        hour, ampm = int(t.group(1)), (t.group(3) or "").upper()
        hour = hour % 12 + 12 * (ampm == "PM") if ampm else hour
        at = base.replace(hour=hour % 24, minute=int(t.group(2)) % 60, second=0, microsecond=0)
        if not ampm and hour < 12 and at < base - timedelta(hours=1):
            at += timedelta(hours=12)  # "by 3:30 EST" said at 14:00 means 15:30
        if at < base - timedelta(hours=1):
            at += timedelta(days=1)
        return at.timestamp()
    except Exception:
        return 0


def work_hold(jobs, reply, ended, now):
    """(kind, words) when work still runs in a window whose claude process is alive: background jobs it
    started, or a last message that says it is waiting on work and will report back. None once that work has ended,
    or JOB_HOLD seconds after its last turn ended."""
    if now - ended >= JOB_HOLD:
        return None
    if jobs:
        return "jobs", (f"{len(jobs)} background job{'s' * (len(jobs) != 1)} it started still run "
                        f"({'; '.join(list(jobs.values())[:3])})")
    if wait_status_line(reply):
        until = min((wait_until(reply, ended) or ended + JOB_HOLD) + WAIT_LATE, ended + JOB_HOLD)
        if now < until:
            return "waiting", (f"its last message says it is waiting on work and will report back; held until "
                               f"{est(until, '%H:%M %Z')} at the latest")
    return None


def running_work(name, w, proc=None):
    """(kind, words) for work still running in a worker's window, read fresh, or None."""
    proc = proc or claude_proc(name)
    path = transcript_of(w)
    if not proc or not path:
        return None
    act = window_activity({**w, "name": name, "transcript_path": path}) or {}
    ended = act.get("ended") or time.time()
    return work_hold(background_jobs(path, since=proc_start(proc[0])), window_reply(path), ended, time.time())


def close_hold(name, w, now=None):
    """(kind, words) saying why a window whose tasks are all DONE is not closed yet, or None when it may
    close now. Never during a turn (the operator's own, or a router message's); not until DONE_CLOSE seconds after
    its last turn ended, so the operator can read the answer and type a follow-up; and not until OPERATOR_CLOSE
    seconds after the operator last typed in it."""
    now = now or time.time()
    if w.get("term_sent"):
        return None  # already being stopped
    try:
        since = (CLOSING / name).stat().st_mtime
    except OSError:
        return None
    path = transcript_of(w)
    try:
        key = (path, os.path.getsize(path)) if path else None
    except OSError:
        key = None
    if key and _closing.get(name, (None,))[0] != key:  # read again only when the transcript grew
        tw = {**w, "transcript_path": path}
        proc = claude_proc(name)
        _closing[name] = (key, window_activity(tw), operator_typed_last(tw, now - OPERATOR_CLOSE - 3600),
                          background_jobs(path, since=proc_start(proc[0]) if proc else 0), window_reply(path))
    act, typed, jobs, reply = _closing[name][1:] if key else (None, 0, {}, "")
    # A turn that started after the DONE turn ended (its Stop hook made the marker) and is still writing to the
    # transcript. Comparing times keeps a DONE turn whose end entry is missing from holding the window for ever.
    try:
        writing = bool(key) and now - os.path.getmtime(path) < 1800  # a turn silent for 30 minutes is not running
    except OSError:
        writing = False
    if act and act["busy"] and (act["since"] or 0) > since - 1 and writing:
        return "busy", "a turn is in progress in its window"
    ended = max(since, (act or {}).get("ended") or 0)
    work = work_hold(jobs, reply, ended, now) if (jobs or reply) else None
    if work and claude_proc(name):  # no window process, nothing runs in it
        return work
    if now - ended < DONE_CLOSE:
        return "grace", f"its last turn ended at {est(ended, '%H:%M:%S %Z')}"
    if typed and now - typed < OPERATOR_CLOSE:
        return "operator", f"the operator typed in it at {est(typed, '%H:%M:%S %Z')}"
    return None


def finish_worker(name, conf):
    """A worker sent DONE for every task it holds and ended its turn: once close_hold allows it, stop its claude
    process, then close its window."""
    w = load(WORKERS / f"{name}.json") or {}
    if w.get("kept"):  # a kept window is closed only by `close-window <worker>`
        (CLOSING / name).unlink(missing_ok=True)
        return
    if open_tasks(w) and not w.get("term_sent"):  # the router gave it a new task before it closed
        (CLOSING / name).unlink(missing_ok=True)
        _held.pop(name, None)
        daemon_log(f"close called off {name}: it got {tasks_words(open_tasks(w))} before its window closed")
        return
    hold = close_hold(name, w)
    if hold:
        if _held.get(name) != hold[0]:
            _held[name] = hold[0]
            daemon_log(f"close held {name}: {hold[1]}; its window closes once the work running in it has ended, "
                       f"{DONE_CLOSE:.0f} s after its last turn and {OPERATOR_CLOSE:.0f} s after the operator last "
                       f"typed in it")
        return
    _held.pop(name, None)
    if not w.get("term_sent"):
        daemon_log(f"closing {name}: idle {DONE_CLOSE:.0f} s after DONE, no turn or background job running, and the "
                   f"operator has not typed in it for {OPERATOR_CLOSE:.0f} s")
    tty, gone = stop_claude(name, w)
    if gone:
        close_window(tty, conf["worker_terminal"])
        mark_closed(name)


def cmd_keep(a):
    """mark a worker window (or agy task console) kept open, so no automatic close closes it."""
    agy_rec = agy_task_for_worker(a.worker)
    if agy_rec and not (WORKERS / f"{a.worker}.json").exists():
        return cmd_agy_keep(argparse.Namespace(task=agy_rec["task"], off=a.off))
    w = load(WORKERS / f"{a.worker}.json")
    if not w:
        sys.exit(f"no worker {a.worker}")
    if a.off:
        update_worker(a.worker, kept=0)
        print(f"RELEASED {a.worker}: its window is no longer kept open. It closes after its next DONE as usual, "
              f"or by close idle.")
        return
    if w.get("state") == "closed":
        sys.exit(f"NOT_LIVE {a.worker}: its window is already closed. Nothing was kept.")
    update_worker(a.worker, kept=time.time())
    (CLOSING / a.worker).unlink(missing_ok=True)  # a DONE close not yet carried out is called off
    print(f"KEPT {a.worker}: its window stays open after DONE and is skipped by close idle, until close-window "
          f"{a.worker} or keep {a.worker} --off.")


def cmd_close_window(a):
    """Close a named worker's window (or an agy task console) on request. A window that is already gone is just marked closed."""
    agy_rec = agy_task_for_worker(a.worker)
    if agy_rec and not (WORKERS / f"{a.worker}.json").exists():
        if a.idle and agy_rec.get("kept"):
            print(f"KEPT {agy_rec.get('key', a.worker)}: the operator keeps this agy console open.")
            return
        if a.idle and agy_rec.get("state") == "running" and not a.force:
            sys.exit(f"REFUSED {agy_rec.get('key', a.worker)} is still running task {agy_rec['task']}. Pass --force or use agy stop {agy_rec['task']}.")
        return cmd_agy_stop(argparse.Namespace(task=agy_rec["task"], force=a.force))
    conf, w = cfg(), load(WORKERS / f"{a.worker}.json")
    if not w:
        sys.exit(f"no worker {a.worker}")
    if a.idle and w.get("kept") and w.get("state") != "closed":  # `close idle` leaves a kept window open
        print(f"KEPT {a.worker}: the operator keeps this window open. Close it only with close-window {a.worker}.")
        return
    proc = claude_proc(a.worker)
    if not proc:
        ids = mark_closed(a.worker, kinds=None, note="worker window gone")
        close_window(w.get("tty", ""), conf["worker_terminal"], fresh=False)
        print(f"GONE {a.worker}: no window was running. Marked closed"
              f"{', items ' + ' '.join(map(str, ids)) + ' closed' if ids else ''}.")
        return
    busy = [i["id"] for i in items() if i["worker"] == a.worker]
    if not a.force and (w.get("state") in ("running", "spawning") or busy):
        why = f"state {w.get('state')}" + (f", open items {' '.join(map(str, busy))}" if busy else "")
        sys.exit(f"REFUSED {a.worker} is not idle ({why}). Ask the operator, then pass --force to close it anyway.")
    work = None if a.force else running_work(a.worker, w, proc)
    if work:  # work the operator ordered in the window may still run there after DONE
        sys.exit(f"REFUSED {a.worker} is not idle ({work[1]}). Ask the operator, then pass --force to close it anyway.")
    update_worker(a.worker, term_sent=0)
    end = time.time() + 40
    while True:
        tty, gone = stop_claude(a.worker, load(WORKERS / f"{a.worker}.json") or w)
        if gone or time.time() > end:
            break
        time.sleep(0.5)
    if not gone:
        sys.exit(f"FAILED {a.worker}: its claude process did not exit")
    time.sleep(1)  # let the terminal see the process end, or it counts the tab as busy
    close_window(tty, conf["worker_terminal"])
    ids = mark_closed(a.worker, kinds=None, note="window closed by router")
    left = not QUIET and tty and window_open(tty, conf["worker_terminal"])
    print(f"CLOSED {a.worker} ({tty or 'no tty'}){', items ' + ' '.join(map(str, ids)) + ' closed' if ids else ''}"
          + (". The window is still open: close it by hand." if left else "."))


def cmd_watch(a):
    end = time.time() + a.timeout
    pos = int(read(CURSOR)) if CURSOR.exists() else 0
    exit_on_event = bool(getattr(a, "exit_on_event", False) or (not getattr(a, "stream", False) and engine_name() == "agy"))
    last_stall_check = 0.0
    stall_poll = max(1.0, min(10.0, float(os.environ.get("ROUTER_AGY_WATCH_STALL_POLL") or 10)))
    while time.time() < end:
        WATCHING.touch()
        now_w = time.time()
        if last_stall_check == 0.0 or now_w - last_stall_check >= stall_poll:
            last_stall_check = now_w
            try:
                agy_check_silent_stalls(now_w)
            except Exception:
                pass
        batch = []
        if EVENTS.exists():
            with lock():
                cur_pos = int(read(CURSOR)) if CURSOR.exists() else pos
                with open(EVENTS, "rb") as f:
                    f.seek(cur_pos)
                    while True:
                        line = f.readline()
                        if not line.endswith(b"\n"):
                            break
                        cur_pos = f.tell()
                        batch.append(line)
                if batch:
                    write(CURSOR, str(cur_pos))
                    pos = cur_pos
        if batch:
            if exit_on_event:
                time.sleep(0.2)  # brief settle to pick up simultaneous lines from the same daemon tick
                with lock():
                    cur_pos = int(read(CURSOR)) if CURSOR.exists() else pos
                    with open(EVENTS, "rb") as f:
                        f.seek(cur_pos)
                        while True:
                            line = f.readline()
                            if not line.endswith(b"\n"):
                                break
                            cur_pos = f.tell()
                            batch.append(line)
                    if cur_pos != pos:
                        write(CURSOR, str(cur_pos))
                        pos = cur_pos
            for line in batch:
                e = json.loads(line)
                print(f"{e['type']} {e['id']} {e['worker']} {e['kind']}" + (f" {e['more']}" if e.get("more") else ""), flush=True)
            if exit_on_event:
                return
        time.sleep(a.interval)
    live = watched()  # the last line tells the router whether to start the watch again
    print(f"WATCH_ENDED 0 router RESTART {len(live)} worker{'s' * (len(live) != 1)} still hold tasks "
          f"({', '.join(w['name'] for w in live)}): start MONITOR again now" if live else
          "WATCH_ENDED 0 router IDLE no worker holds a task: leave MONITOR stopped", flush=True)


# Items the operator settles by typing in the worker's own window. A dialog item (PERMISSION, FORM, LOGIN_DIALOG,
# STARTUP_BLOCKED) closes when its dialog clears, so it is left to that.
WINDOW_ANSWERS = {"NEEDS_INPUT", "BLOCKED", "FAILED", "LOGIN"}
_scanned = {}  # item id -> (transcript, size) already read with no answer found: unchanged, it is not read again


def operator_words_since(w, since):
    """The first words the operator typed in the worker's window after time since, and when, or None."""
    path = transcript_of(w)
    if not path:
        return None
    resumes = [x["t"] for x in resume_log() if x.get("worker") == w.get("name") and x.get("event") == "typed"]
    first = None
    try:
        for r in entries_backward(path):
            t = entry_time(r)
            if t and t <= since:
                break
            p = prompt_of(r, resumes)
            if p and p[0] == "operator" and t > since:
                first = (p[1], t)
    except OSError:
        return None
    return first


def answered_in_window(item):
    """Close an open question, block, failure, or sign-in the operator answered by typing in that worker's window
    after the worker raised it, with the operator's words as the answer in the Results tab. True if closed."""
    w = load(WORKERS / f"{item['worker']}.json")
    path = transcript_of(w) if w else ""
    if not path:
        return False
    try:
        key = (path, os.path.getsize(path))
    except OSError:
        return False
    if _scanned.get(item["id"]) == key:
        return False
    # From the worker's report that raised the item, which the router files a little later, else from the item.
    since = item["created"]
    if item.get("from_report") and since - 900 < w.get("reported_at", 0) <= since:
        since = w["reported_at"]
    hit = operator_words_since({**w, "transcript_path": path}, since)
    if not hit:
        _scanned[item["id"]] = key
        return False
    words, when = hit
    note = "answered in the worker window"
    update_item(item["id"], state="closed", note=note, resolved="operator")
    record_result({"key": f"answer:{item['id']}", "kind": "ANSWER", "worker": item["worker"], "task": item.get("task"),
                   "title": item.get("title", ""), "item": item["id"], "question": item["text"],
                   "options": item["options"], "answer": words, "how": note})
    daemon_log(f"item {item['id']} ({item['worker']} {item['kind']}) closed: the operator answered in the worker "
               f"window at {est(when, '%H:%M %Z')}")
    _scanned.pop(item["id"], None)
    return True


def unlabel(text):
    """text without its label heading lines (`## ✅ DONE`, `## 🔵 ANSWER`), which say nothing about the answer."""
    return "\n".join(l for l in str(text).splitlines() if not re.fullmatch(r"\s*#{1,6}\s*\W*\s*[A-Z][A-Z _]*\s*", l))


def operator_words_in_turn(path, worker, start):
    """Everything the operator typed in the window from time start on (this turn), oldest first."""
    resumes = [x["t"] for x in resume_log() if x.get("worker") == worker and x.get("event") == "typed"]
    out = []
    for r in entries_backward(path):
        t = entry_time(r)
        if t and t < start - 1:
            break
        p = prompt_of(r, resumes)
        if p and p[0] == "operator" and p[1] not in out:
            out.insert(0, p[1])
    return out


def record_window_turn(worker, data, path, work=None):
    """the worker's Stop hook. A turn the operator typed in the worker's own window (as its prompt, or
    mid-turn while the worker worked) goes to the Results tab: the operator's words and the worker's final answer,
    the one message the window showed them. Turns of one conversation (same session, less than TALK_STRETCH seconds
    apart) share one entry. The daemon raises TALK for it once the conversation is quiet (talk_due). work: the turn a background job woke that ended the work the operator ordered: its result joins that conversation."""
    if not path or not os.path.exists(path):
        return
    rec = load(WORKERS / f"{worker}.json") or {}
    act = window_activity({**rec, "name": worker, "transcript_path": path})
    if not act or not (work or operator_turn(act)):
        return
    answer = last_reply(data, path).strip()
    if not answer:
        return
    start = act["since"] or act["at"] or time.time()
    words = [work["words"]] if work else operator_words_in_turn(path, worker, start) or [act["words"]]
    now, task = time.time(), rec.get("task")
    ex = {"t0": start, "t": now, "q": "\n".join(words), "a": answer[:TALK_CHARS], **({"work": True} if work else {})}
    title = (open_tasks(rec).get(task) or worker_title({**rec, "name": worker})) if task else ""
    mark = worker_mark(worker)
    with lock():
        kept = load(RESULTS, []) or []
        prev = next((r for r in reversed(kept) if r.get("kind") == "WINDOW" and r.get("worker") == worker), None)
        if prev and prev.get("transcript") == path and (work or start - prev["exchanges"][-1]["t"] < TALK_STRETCH):
            exchanges = [e for e in prev["exchanges"] if abs(e["t0"] - start) > 1] + [ex]  # a turn sent back: once
            entry = {**prev, "exchanges": exchanges[-TALK_KEEP:]}
        else:
            entry = {"key": f"window:{worker}:{int(start)}", "kind": "WINDOW", "worker": worker, "task": task,
                     "title": title, "transcript": path, "exchanges": [ex]}
        entry.update(t=now, mark=mark, question=ex["q"], answer=ex["a"], announced=False, finished=bool(work))
        save(RESULTS, ([r for r in kept if r.get("key") != entry["key"]] + [entry])[-MAX_RESULTS:])
    daemon_log(f"turn end {worker}: the operator's turn in its window went to the Results tab "
               f"({len(entry['exchanges'])} exchange{'s' * (len(entry['exchanges']) != 1)} in this conversation)")


def operator_turn(act):
    """The same test as turn_verdict's "operator": a turn a job woke is the operator's only if they typed during it."""
    return act["by"] == "operator" and (act["start_by"] != "job" or (act["at"] or 0) > (act["since"] or 0))


def track_window_work(worker, data, path):
    """the worker's Stop hook. Work the operator orders by typing in a window that holds no router task
    (its tasks are DONE) is tracked as window_work from the turn that leaves it running (background jobs, or a last
    message that says it will report back) until a later turn ends with none: that turn's result goes to the Results
    tab and the router (TALK). The window is not closed meanwhile (close_hold), and if it closes first anyway,
    mark_closed raises LOST."""
    rec = load(WORKERS / f"{worker}.json") or {}
    act = window_activity({**rec, "name": worker, "transcript_path": path}) if path and os.path.exists(path) else None
    if not act:
        return
    proc = claude_proc(worker)
    reply = last_reply(data, path)
    jobs = background_jobs(path, since=proc_start(proc[0]) if proc else 0)
    pending = bool(jobs) or wait_status_line(reply)
    work = rec.get("window_work")
    if not work:
        if pending and operator_turn(act) and not open_tasks(rec):
            update_worker(worker, window_work={"since": act["since"] or act["at"] or time.time(),
                                               "words": act["words"][:2000], "transcript": path})
            daemon_log(f"window work {worker}: the operator's turn in its window ended with work still running "
                       f"({len(jobs)} background job{'s' * (len(jobs) != 1)}"
                       f"{', a wait status line' if wait_status_line(reply) else ''}); watching it until it ends")
        return
    if pending:
        return
    update_worker(worker, window_work=None)
    if not operator_turn(act):  # an operator's turn was already recorded with its answer
        record_window_turn(worker, data, path, work=work)
    daemon_log(f"window work {worker}: the work the operator ordered in its window ended; its result went to the "
               f"Results tab")


def talk_line(r, n):
    """The one line the router prints for a conversation in a worker's window: who, the task, the operator's latest
    words, the worker's answer in brief, and where the whole conversation is."""
    k = len(r.get("exchanges") or [])
    task = f", {task_ref(r['task'], r.get('title', ''))}" if r.get("task") else ""
    if r.get("finished"):
        return (f'{r.get("mark", "")}{r["worker"]}{task}, in its window: the work you ordered ("{clip(r["question"], 80)}") '
                f'finished: {brief(unlabel(r["answer"]), 160)} (Results r{n})')
    return (f'{r.get("mark", "")}{r["worker"]}{task}, in its window: you said "{clip(r["question"], 80)}"; it '
            f'answered: {brief(unlabel(r["answer"]), 160)}'
            + (f" ({k} exchanges, all in Results r{n})" if k > 1 else f" (Results r{n})"))


def talk_due(now):
    """raise TALK once for each conversation the operator had in a worker window that has been quiet
    TALK_QUIET seconds, so the router learns of it without asking. Not while the operator's next turn is running
    there, and not when the worker's own report since already told the router (anything but an UPDATE, which the
    router does not print)."""
    for n, r in enumerate(load(RESULTS, []) or [], 1):
        if r.get("kind") != "WINDOW" or r.get("announced") or now - r["exchanges"][-1]["t"] < TALK_QUIET:
            continue
        last, w = r["exchanges"][-1], load(WORKERS / f"{r['worker']}.json") or {}
        told = (w.get("report_state") not in ("", None, "UPDATE") and w.get("reported_at", 0) >= last["t0"] - 1
                and w.get("transcript_path") == r.get("transcript"))
        if not told and w.get("state") != "closed" and window_alive(r["worker"]):
            act = window_activity({**w, "transcript_path": r.get("transcript") or transcript_of(w)})
            if act and act["busy"] and act["by"] == "operator" and (act["at"] or 0) > last["t"]:
                continue  # the operator is still talking to it: one line when they are done
        with lock():
            kept = load(RESULTS, []) or []
            for x in kept:
                if x.get("key") == r["key"]:
                    x["announced"] = True
            save(RESULTS, kept)
            if not told:
                emit("TALK", {"id": r.get("task") or 0, "worker": r["worker"], "kind": "WINDOW"}, talk_line(r, n))
        daemon_log(f"window talk {r['worker']}: " + ("its own report already told the router" if told else
                                                      "quiet; the router was told (TALK)"))


_unwatched_since = 0  # when the daemon first saw workers holding tasks with no watch running
_trust_last_check = 0.0  # last daemon scan of projects_root for brand-new folders/worktrees
_trust_root_mtime = -1.0


def tick():
    global _trust_last_check, _trust_root_mtime
    conf, now = cfg(), time.time()
    try:
        if conf.get("auto_trust_projects_root", True) is not False and conf.get("projects_root"):
            rpath = Path(conf["projects_root"]).expanduser()
            rmtime = rpath.stat().st_mtime if rpath.is_dir() else -1.0
            if _trust_last_check == 0.0 or rmtime != _trust_root_mtime or now - _trust_last_check >= 30.0:
                added = auto_trust_projects_root(conf)
                _trust_last_check, _trust_root_mtime = now, rmtime
                if added:
                    shown = ", ".join(Path(x).name for x in added[:5]) + (" ..." if len(added) > 5 else "")
                    daemon_log(f"auto-trusted {len(added)} folder{'s' * (len(added) != 1)} under projects_root: {shown}")
    except Exception as exc:
        print(f"auto-trust check failed: {exc}", file=sys.stderr, flush=True)
    try:
        agy_tasks_check(now)
    except Exception as exc:
        print(f"agy task check failed: {exc}", file=sys.stderr, flush=True)
    try:
        poll_inbound(conf)
    except Exception as exc:
        print(f"inbound poll failed: {exc}", file=sys.stderr, flush=True)
    away = is_away()[0]
    PRESENT.unlink(missing_ok=True) if away else PRESENT.touch()
    for w in workers():
        if w.get("state") == "spawning" and now - w.get("spawned", now) > conf["startup_grace_seconds"]:
            if not window_alive(w["name"]):  # nothing to accept in a window that is not there: the router retries
                withdraw(failed_start(w["name"], conf), "its window did not start")
                add_item(w["name"], "FAILED", "Its window did not start: no claude process is running for it. "
                                              "There is no window for the operator to act in.")
                continue
            update_worker(w["name"], state="stuck")
            if not any(i["worker"] == w["name"] and i["kind"] == "STARTUP_BLOCKED" for i in items()):
                (STARTUP / w["name"]).touch()
                add_item(w["name"], "STARTUP_BLOCKED", "Window did not finish starting. Check for a trust or login prompt.")
    try:
        talk_due(now)
    except Exception as exc:
        print(f"talk check failed: {exc}", file=sys.stderr, flush=True)
    for marker in CLOSING.iterdir():
        try:
            finish_worker(marker.name, conf)
        except OSError as exc:
            print(f"close {marker.name} failed: {exc}", file=sys.stderr, flush=True)
    for item in items():  # an item that sends the operator to a window is only kept while that window exists
        w = load(WORKERS / f"{item['worker']}.json") or {}
        if (item["kind"] in WINDOW_KINDS and item["worker"] != "router" and w.get("state") not in (None, "closed")
                and not window_alive(item["worker"])):
            withdraw(mark_closed(item["worker"], kinds=WINDOW_KINDS, note="worker window gone"), "that worker has no window")
            if open_tasks(w):
                add_item(item["worker"], "FAILED", f"Its window closed while it waited on {item['kind']}. "
                                                   f"There is no window for the operator to act in.")
    for w in workers():  # a window that vanished with tasks open (a crash, a restart of the Mac): the router retries
        if (w.get("state") in WATCHED_STATES and w.get("state") != "spawning" and w.get("started") and open_tasks(w)
                and not (CLOSING / w["name"]).exists()):
            if window_alive(w["name"]):
                if w.get("missing"):
                    update_worker(w["name"], missing=0)
            elif not w.get("missing"):
                update_worker(w["name"], missing=now)  # acted on at the next cycle, if it is still gone
            else:
                held = tasks_words(open_tasks(w))
                daemon_log(f"window gone {w['name']}: no claude process and no session end, open tasks {held}")
                withdraw(mark_closed(w["name"], kinds=WINDOW_KINDS, note="worker window gone"), "that worker has no window")
                update_worker(w["name"], missing=0)
                add_item(w["name"], "FAILED", f"Its window closed without a word while it held {held}: no claude "
                                              f"process is running for it. There is no window for the operator to act in.")
        pending = {k: t for k, t in (w.get("done_pending") or {}).items() if now - t < DONE_GRACE}
        if pending != (w.get("done_pending") or {}):  # a verified DONE the router has not filed: remind it once
            for k in set(w["done_pending"]) - set(pending):
                with lock():
                    emit("DONE", {"id": int(k), "worker": w["name"], "kind": "UNREPORTED"})
            update_worker(w["name"], done_pending=pending)
        due = nudge_due(w, now) if window_alive(w["name"]) else None
        if due:  # idle with a task open and no report: the router sends it a CHECK
            act, jobs = due
            update_worker(w["name"], nudged_at=now, nudged_turn=act["ended"])
            idle = ago(act["ended"], now)
            daemon_log(f"idle {w['name']}: {idle} since its turn ended with {tasks_words(open_tasks(w))} open and no "
                       f"report; {len(jobs)} background job{'s' * (len(jobs) != 1)} running. Asking the router to "
                       f"send it a CHECK")
            with lock():
                emit("NUDGE", {"id": w.get("task") or 0, "worker": w["name"], "kind": "IDLE"},
                     f"{idle}, {len(jobs)} background job{'s' * (len(jobs) != 1)}")
    if not QUIET or "ROUTER_WATCH_GRACE" in os.environ:  # the router itself is not watching: tell the operator
        mine = [i for i in items() if i["worker"] == "router" and i.get("unwatched")]
        live = watched()
        global _unwatched_since
        _unwatched_since = (_unwatched_since or now) if live and not watch_alive() else 0
        if _unwatched_since and now - _unwatched_since >= WATCH_GRACE and not mine:
            add_item("router", "FAILED", f"The router is not watching its workers: no watch has run for "
                     f"{max(1, int(WATCH_GRACE // 60))} minutes while {len(live)} of them hold tasks "
                     f"({', '.join(w['name'] for w in live)}). Type status in the router window: it starts watching "
                     f"again when that turn ends. If the router window is closed, start the router again.",
                     wake=False, unwatched=True)
        elif mine and (not live or watch_alive()):
            for i in mine:
                update_item(i["id"], state="closed", resolved="router", note="the router is watching again")
    due, texting = [], texts_on(conf)
    for item in items():
        waited = now - item["created"]
        router_retries = (item["kind"] in RETRY_KINDS and not item.get("gave_up") and waited < conf["ack_seconds"]
                          and item["worker"] != "router")
        if not item["alerted"] and not router_retries:  # a failure the router is still retrying does not alert
            notify(*alert_words(item))
            if not away:
                raise_router()
            item = update_item(item["id"], alerted=True)
        minutes = conf.get("project_overrides", {}).get(worker_project(item["worker"]), {}).get("auto_default_minutes")
        if (minutes is not None and away and item["kind"] == "NEEDS_INPUT" and item["default"]
                and not item.get("auto_default") and waited >= float(minutes) * 60):
            item = update_item(item["id"], auto_default=True)
            with lock():
                emit("AUTODEFAULT", item)
            continue
        if item["kind"] in WINDOW_ANSWERS and item["worker"] != "router" and answered_in_window(item):
            continue
        if item["texted"]:
            continue
        if not texting or item["created"] < conf.get("texts_since", 0):  # texts off, or the item is older
            continue  # than the switch turned back on: no ESCALATE and no backstop; the desktop alert above stays
        # Texts go out only while the operator is away. Present, an item past its deadline waits, and is texted the
        # first tick the operator is away with it still open. The router's own items (its failed turn) are texted
        # either way: the router may be down, and the backstop text is how the operator learns that.
        held = not away and item["worker"] != "router"
        if not item["escalated"] and waited >= conf["ack_seconds"]:
            if held:
                if not item.get("held"):
                    update_item(item["id"], held=True)
                    daemon_log(f"item {item['id']} ({item['worker']} {item['kind']}) reached its deadline while the "
                               f"operator is present: not texted; it is texted if the operator goes away with it open")
                continue
            item = update_item(item["id"], escalated=True, escalated_at=now)
            with lock():
                emit("ESCALATE", item)
        elif (item["escalated"] and not held and
              now - item.get("escalated_at", item["created"] + conf["ack_seconds"]) >= conf["backstop_seconds"]):
            due.append(item)
    if texting:
        flush_backstops(due, now, conf)


def alert_words(item):
    """the desktop alert names who needs what and for which task, not only the item's number and kind, so
    a sign-in tab or prompt that appears at the same time is not a mystery."""
    head = f"#{item['id']} {worker_mark(item['worker'])}{item['worker']} {item['kind']}"
    label = task_label(item)
    return (f"{router_label()}: {head}", " ".join(item["text"].split())[:220],
            f"{KIND_WORDS.get(item['kind'], item['kind'])}" + (f" · {label}" if label else ""))


DAEMON_IPC_FILE = STATE / "daemon-ipc.json"
_IPC_SIMPLE_CMDS = frozenset({"status", "queue", "projects", "texts", "away"})


def ipc_allowed_argv(argv):
    """True when argv is a pure read-only CLI command safe to serve from the warm daemon IPC listener."""
    if not isinstance(argv, list) or not argv:
        return False
    cmd = str(argv[0])
    rest = [str(x) for x in argv[1:]]
    if any(a in ("-h", "--help") for a in rest):
        return False
    if cmd in _IPC_SIMPLE_CMDS:
        return len(rest) == 0
    if cmd == "results":
        return not any(a in ("--watch", "--tab") or a.startswith("--parent") for a in rest)
    if cmd == "learnings":
        return True
    return False


class _ThreadLocalStream:
    """Thread-local stdio proxy so the daemon IPC thread captures command output without disturbing daemon.log."""

    def __init__(self, real):
        self._real = real
        self._local = threading.local()

    def set_buf(self, buf):
        self._local.buf = buf

    def _cur(self):
        return getattr(self._local, "buf", None) or self._real

    def write(self, s):
        return self._cur().write(s)

    def flush(self):
        return self._cur().flush()

    def __getattr__(self, name):
        return getattr(self._cur(), name)


class _DaemonIPCServer:
    """Localhost-only authenticated read-only IPC server for bin/_rc.py (cuts Windows CLI latency from ~250ms to ~50ms)."""

    def __init__(self, script_mtime):
        self.script_mtime = int(script_mtime)
        self.token = os.urandom(16).hex()
        self.sock = None
        self.port = 0
        self._stop = threading.Event()
        self._thread = None
        self._real_out = None
        self._real_err = None
        self._tl_out = None
        self._tl_err = None
        self._exec_lock = threading.Lock()

    def start(self):
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", 0))
        s.listen(16)
        s.settimeout(0.5)
        self.sock = s
        self.port = s.getsockname()[1]
        self._real_out, self._real_err = sys.stdout, sys.stderr
        self._tl_out = _ThreadLocalStream(self._real_out)
        self._tl_err = _ThreadLocalStream(self._real_err)
        sys.stdout, sys.stderr = self._tl_out, self._tl_err
        save(DAEMON_IPC_FILE, {"port": self.port, "token": self.token, "pid": os.getpid(), "mtime": self.script_mtime}, mode=0o600)
        self._thread = threading.Thread(target=self._serve, name="router-ipc", daemon=True)
        self._thread.start()
        return self.port

    def _handle(self, conn):
        import hmac, io
        with conn:
            conn.settimeout(1.5)
            chunks = []
            total = 0
            while total < 32768:
                buf = conn.recv(4096)
                if not buf:
                    break
                chunks.append(buf)
                total += len(buf)
                if b"\n" in buf:
                    break
            try:
                req = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
            except ValueError:
                return
            if not isinstance(req, dict):
                return
            tok = str(req.get("token") or "")
            argv = req.get("argv")
            if not hmac.compare_digest(tok, self.token) or not ipc_allowed_argv(argv):
                conn.sendall(b'{"ok":false}\n')
                return
            out_buf, err_buf = io.StringIO(), io.StringIO()
            rc = 0
            with self._exec_lock:
                old_cols, old_lines = os.environ.get("COLUMNS"), os.environ.get("LINES")
                try:
                    if isinstance(req.get("cols"), int) and req["cols"] > 10:
                        os.environ["COLUMNS"] = str(req["cols"])
                    if isinstance(req.get("lines"), int) and req["lines"] > 5:
                        os.environ["LINES"] = str(req["lines"])
                    self._tl_out.set_buf(out_buf)
                    self._tl_err.set_buf(err_buf)
                    try:
                        main([str(x) for x in argv])
                    except SystemExit as exc:
                        if isinstance(exc.code, int):
                            rc = exc.code
                        elif exc.code:
                            err_buf.write(str(exc.code) + "\n")
                            rc = 1
                except Exception as exc:
                    err_buf.write(f"ipc error: {exc}\n")
                    rc = 1
                finally:
                    self._tl_out.set_buf(None)
                    self._tl_err.set_buf(None)
                    if old_cols is None:
                        os.environ.pop("COLUMNS", None)
                    else:
                        os.environ["COLUMNS"] = old_cols
                    if old_lines is None:
                        os.environ.pop("LINES", None)
                    else:
                        os.environ["LINES"] = old_lines
            resp = json.dumps({"ok": True, "rc": rc, "stdout": out_buf.getvalue(), "stderr": err_buf.getvalue()},
                              ensure_ascii=False).encode("utf-8") + b"\n"
            conn.sendall(resp)

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            try:
                self._handle(conn)
            except Exception:
                pass

    def stop(self):
        self._stop.set()
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=1.0)
        if self._real_out is not None:
            sys.stdout = self._real_out
            self._real_out = None
        if self._real_err is not None:
            sys.stderr = self._real_err
            self._real_err = None
        try:
            cur = load(DAEMON_IPC_FILE) or {}
            if cur.get("pid") == os.getpid():
                DAEMON_IPC_FILE.unlink(missing_ok=True)
        except OSError:
            pass


def daemon_running():
    """True when the background daemon currently holds state/daemon.lock."""
    lock_path = STATE / "daemon.lock"
    if not lock_path.exists():
        return False
    try:
        with open(lock_path, "a+") as f:
            acquire(f, block=False)
            release(f)
            return False
    except OSError:
        return True


def cmd_daemon(a):
    holder = open(STATE / "daemon.lock", "a+")
    try:
        acquire(holder, block=False)
    except OSError:
        holder.close()
        print(f"{est(time.time())} daemon already running", flush=True)
        return
    daemon_pid_file = STATE / "daemon.pid"
    ipc_srv = None
    try:
        write(daemon_pid_file, f"{os.getpid()}\n")
        if not a.once:
            daemon_log(f"daemon started (pid {os.getpid()})")
        script = Path(__file__).resolve()
        loaded = script.stat().st_mtime
        if not a.once and (not QUIET or os.environ.get("ROUTER_ENABLE_IPC") == "1"):
            try:
                ipc_srv = _DaemonIPCServer(script.stat().st_mtime_ns)
                ipc_srv.start()
            except OSError as exc:
                ipc_srv = None
                daemon_log(f"daemon IPC start skipped: {exc}")
        while True:
            if not a.once and script.stat().st_mtime != loaded:
                daemon_log(f"routerctl.py changed. Reloading the daemon (old pid {os.getpid()}).")
                if ipc_srv:
                    ipc_srv.stop()
                    ipc_srv = None
                os.execv(sys.executable, [sys.executable, _rc_entry(), "daemon"])
            try:
                agy_process_launch_queue()
            except Exception as exc:
                print(f"launch queue failed: {exc}", file=sys.stderr, flush=True)
            try:
                tick()
            except Exception as exc:  # keep alerts alive through a transient failure
                print(f"tick failed: {exc}", file=sys.stderr, flush=True)
            if a.once:
                return
            try:
                daemon_housekeeping()
            except Exception as exc:
                print(f"housekeeping failed: {exc}", file=sys.stderr, flush=True)
            for _ in range(10):  # 10 * 0.5s = 5s between full ticks; launch queue polled every 0.5s
                time.sleep(0.5)
                try:
                    agy_process_launch_queue()
                except Exception as exc:
                    print(f"launch queue failed: {exc}", file=sys.stderr, flush=True)
    finally:
        if ipc_srv:
            ipc_srv.stop()
        try:
            if daemon_pid_file.exists() and read(daemon_pid_file).strip() == str(os.getpid()):
                daemon_pid_file.unlink(missing_ok=True)
        except OSError:
            pass
        if not holder.closed:
            release(holder)
            holder.close()


def expected_agy_rules(base=None):
    """Return the expected agy rule filenames from config/agy-rules/ (or core fallback list)."""
    rdir = Path(base or HOME) / "config" / "agy-rules"
    if rdir.is_dir():
        names = sorted(p.name for p in rdir.glob("*.md"))
        if names:
            return tuple(names)
    return ("whole-task.md", "answer-questions-first.md", "report-to-router.md", "parallel-execution.md",
            "router-skills-index.md", "learned-fast-execution.md", "task-progress.md", "pr-merge-policy.md")


# ---- agy's rules budget, on-demand topic skills, and retired always-on rules ----
# agy gives always-on global rules, enabled plugin rules and the workspace AGENTS.md / GEMINI.md one shared
# 20,000-token budget (defaultRulesBudget) and silently demotes rules past it to file pointers (preventing critical rules from being demoted). The estimate is bytes / 3: on 2026-12-08, 55.6 KB of rules fit and 61.9 KB
# overflowed, so 3 bytes per token is the conservative ratio that matches what agy did.
AGY_SKILLS = Path(os.environ.get("ROUTER_AGY_SKILLS") or Path.home() / ".gemini" / "config" / "skills")
AGY_PLUGINS = Path(os.environ.get("ROUTER_AGY_PLUGINS") or Path.home() / ".gemini" / "config" / "plugins")
AGY_RULES_BUDGET = 20000
AGY_RULES_BYTES_PER_TOKEN = 3.0
AGY_RULES_SAFE_PCT = 0.92  # headroom so a slightly larger AGENTS.md never pushes a critical rule out
AGY_CRITICAL_RULES = ("answer-questions-first.md", "task-progress.md", "report-to-router.md", "whole-task.md",
                      "learned-fast-execution.md", "parallel-execution.md", "pr-merge-policy.md")
# Always-on rule file -> the skill that now holds its content. Install moves a leftover copy out of agy's rules folder
# (to rules-retired/, never deleted) once that skill is installed.
RETIRED_AGY_RULES = {
    "learned-swarm-under-router.md": "swarm-under-router",
}
# Always-on rule files folded into another always-on rule (moved to rules-retired/ once the target rule is installed).
FOLDED_AGY_RULES = {}


def render_agy_doc(text, dest_home=None):
    """Render macOS placeholders and strip any Windows-only conditional blocks in shipped agy rules and skills.
    Idempotent on already-rendered text."""
    raw_home = dest_home or HOME
    try:
        home_p = Path(raw_home).expanduser().resolve()
    except OSError:
        home_p = Path(raw_home)
    out = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    out = re.sub(r"\n?<!--\s*os:windows\s*-->.*?<!--\s*/os:windows\s*-->\n?", "\n", out, flags=re.S)
    out = re.sub(r"<!--\s*/?os:macos\s*-->\n?", "", out)
    repls = {
        "{{PY}}": "python3",
        "{{ROUTER_HOME}}": str(home_p),
        "{{ROUTERCTL}}": str(home_p / "bin" / "routerctl.py"),
    }
    for k, v in repls.items():
        if k in out:
            out = out.replace(k, v)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out


def _write_utf8_lf(path, text):
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text.replace("\r\n", "\n").replace("\r", "\n"))
# Plugin always-on rules that are reference material, turned into a skill inside the same plugin (files kept verbatim).
AGY_PLUGIN_RULE_SKILLS = {}
AGY_FRONT_TRIGGER_RE = re.compile(r"\A---\s*\n(.*?)\n---", re.S)


def expected_agy_skills(base=None):
    """The skill names shipped in config/agy-skills/ (or the built-in list)."""
    sdir = Path(base or HOME) / "config" / "agy-skills"
    if sdir.is_dir():
        names = sorted(p.parent.name for p in sdir.glob("*/SKILL.md"))
        if names:
            return tuple(names)
    return AGY_SKILL_NAMES


def _agy_rule_always_on(text):
    """True when a global/plugin rule file is always-on (frontmatter `trigger: always_on`). Files without a trigger
    are not injected inline by agy, so they do not use the budget."""
    m = AGY_FRONT_TRIGGER_RE.match(text.replace("\r\n", "\n"))
    return bool(m and re.search(r"^trigger:\s*['\"]?always_on", m.group(1), re.M))


def _agy_global_rule_files():
    """[(path, bytes)] of always-on global rules and enabled plugin rules agy injects inline."""
    out = []
    dirs = [AGY_RULES]
    if AGY_PLUGINS.is_dir():
        enabled = (load(AGY_PLUGINS.parent / "config.json", {}) or {}).get("plugins") or {}
        for pdir in sorted(AGY_PLUGINS.iterdir()):
            if (pdir / "rules").is_dir() and (enabled.get(pdir.name) or {}).get("enabled", True) is not False:
                dirs.append(pdir / "rules")
    for d in dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.glob("*.md")):
            try:
                raw = p.read_bytes()
            except OSError:
                continue
            if _agy_rule_always_on(raw[:600].decode("utf-8", "replace")):
                out.append((p, len(raw)))
    return out


def _agy_project_rule_bytes(cwd):
    """Bytes of AGENTS.md / GEMINI.md / .agents/rules/*.md that agy loads walking up from cwd to the repo root."""
    if not cwd:
        return 0, []
    total, files, cur = 0, [], Path(cwd).expanduser()
    for _ in range(12):
        cands = [cur / "AGENTS.md", cur / "GEMINI.md"]
        rd = cur / ".agents" / "rules"
        if rd.is_dir():
            cands += sorted(rd.glob("*.md"))
        for p in cands:
            try:
                if p.is_file():
                    total += p.stat().st_size
                    files.append(str(p))
            except OSError:
                pass
        if (cur / ".git").exists() or cur.parent == cur:
            break
        cur = cur.parent
    return total, files


def agy_rules_budget(cwd=None, project_bytes=None):
    """Estimate agy's inline rules use for a task in cwd and whether the critical rules are guaranteed inline."""
    files = _agy_global_rule_files()
    gbytes = sum(n for _, n in files)
    if project_bytes is None:
        project_bytes, pfiles = _agy_project_rule_bytes(cwd)
    else:
        pfiles = []
    tokens = int((gbytes + project_bytes) / AGY_RULES_BYTES_PER_TOKEN + 0.999)
    src = HOME / "config" / "agy-rules"
    missing, stale = [], []
    for name in AGY_CRITICAL_RULES:
        dst = AGY_RULES / name
        try:
            if not dst.is_file():
                missing.append(name)
            elif (src / name).is_file():
                want = render_agy_doc(read(src / name), dest_home=HOME).encode("utf-8")
                have = dst.read_bytes().replace(b"\r\n", b"\n")
                if want != have:
                    stale.append(name)
        except OSError:
            missing.append(name)
    lingering = [p.name for p, _ in files if p.parent == AGY_RULES and (p.name in RETIRED_AGY_RULES or p.name in FOLDED_AGY_RULES)]
    for plugin, (_skill, names, _desc) in AGY_PLUGIN_RULE_SKILLS.items():
        lingering += [n for n in names if (AGY_PLUGINS / plugin / "rules" / n).is_file()]
    within = tokens <= int(AGY_RULES_BUDGET * AGY_RULES_SAFE_PCT)
    return {"tokens": tokens, "budget": AGY_RULES_BUDGET, "global_bytes": gbytes, "project_bytes": project_bytes,
            "global_files": [p.name for p, _ in files], "project_files": pfiles, "within": within,
            "critical_missing": missing, "critical_stale": stale, "lingering": lingering,
            "inline_ok": within and not missing and not stale and src.is_dir()}


def agy_install_rules_and_skills(src_home=None, verbose=False):
    """Copy config/agy-rules into agy's rules folder and config/agy-skills into agy's skills folder, move retired
    always-on rules aside once their skill is installed, and turn reference-only plugin rules into a plugin skill.
    Returns the list of changes. Never touches real ~/.gemini files from a temp copy (selftest)."""
    base = Path(src_home or HOME)
    changes = []
    say = (lambda m: (changes.append(m), print(m))) if verbose else changes.append
    if _safe_global_target(AGY_RULES):
        AGY_RULES.mkdir(parents=True, exist_ok=True)
        for rule in sorted((base / "config" / "agy-rules").glob("*.md")):
            dst = AGY_RULES / rule.name
            rendered = render_agy_doc(read(rule), dest_home=base)
            _write_utf8_lf(dst, rendered)
            say(f"agy rule installed: {dst}")
    if _safe_global_target(AGY_SKILLS):
        for skill in sorted((base / "config" / "agy-skills").glob("*/SKILL.md")):
            dst = AGY_SKILLS / skill.parent.name / "SKILL.md"
            rendered = render_agy_doc(read(skill), dest_home=base)
            if not dst.exists() or dst.read_bytes().replace(b"\r\n", b"\n") != rendered.encode("utf-8"):
                dst.parent.mkdir(parents=True, exist_ok=True)
                _write_utf8_lf(dst, rendered)
                say(f"agy skill installed: {dst}")
    if _safe_global_target(AGY_RULES) and AGY_RULES.is_dir():
        retired_dir = AGY_RULES.parent / "rules-retired"
        for name, skill in RETIRED_AGY_RULES.items():
            old = AGY_RULES / name
            if old.is_file() and (AGY_SKILLS / skill / "SKILL.md").is_file():
                retired_dir.mkdir(parents=True, exist_ok=True)
                os.replace(old, retired_dir / name)
                say(f"agy rule retired: {name} -> skill {skill} (kept in {retired_dir})")
        for name, target_rule in FOLDED_AGY_RULES.items():
            old = AGY_RULES / name
            if old.is_file() and (AGY_RULES / target_rule).is_file():
                retired_dir.mkdir(parents=True, exist_ok=True)
                os.replace(old, retired_dir / name)
                say(f"agy rule folded: {name} -> {target_rule} (kept in {retired_dir})")
    for plugin, (skill, names, desc) in AGY_PLUGIN_RULE_SKILLS.items():
        pdir = AGY_PLUGINS / plugin
        if not pdir.is_dir() or not _safe_global_target(pdir):
            continue
        refs = pdir / "skills" / skill / "references"
        moved = []
        for n in names:
            if (pdir / "rules" / n).is_file():
                refs.mkdir(parents=True, exist_ok=True)
                os.replace(pdir / "rules" / n, refs / n)
                moved.append(n)
        have = sorted(p.name for p in refs.glob("*.md")) if refs.is_dir() else []
        if have:
            body = (f"---\nname: {skill}\ndescription: \"{desc}\"\n---\n\n# {skill}\n\nWritten by the {SELF_HEAL_REPO} install "
                    ". These were always-on plugin rules that overflowed agy's 20,000-token rules budget; "
                    "they are kept verbatim as references here. Read the one that governs your step:\n\n"
                    + "\n".join(f"- `references/{n}`" for n in have) + "\n")
            sk = pdir / "skills" / skill / "SKILL.md"
            if not sk.exists() or read(sk) != body:
                write(sk, body)
        if moved:
            say(f"plugin rules moved to skill {plugin}/{skill}: {', '.join(moved)}")
    return changes


def agy_rules_budget_line(conf=None):
    """(ok, detail) for doctor: the always-on rules plus the largest project rules must fit agy's budget."""
    worst, worst_name = 0, ""
    for r in load(PROJECTS, []) or []:
        n, _ = _agy_project_rule_bytes(r.get("path", ""))
        if n > worst:
            worst, worst_name = n, r.get("name", "")
    b = agy_rules_budget(project_bytes=worst)
    bad = b["critical_missing"] + b["critical_stale"]
    detail = (f"~{b['tokens']} of {b['budget']} tokens ({b['global_bytes'] // 1024} KB always-on rules + "
              f"{worst // 1024} KB largest project rules{f' ({worst_name})' if worst_name else ''}); "
              f"{len(bad)} critical rules at risk" + (f" ({', '.join(bad)})" if bad else "")
              + (f"; leftover always-on topic rules: {', '.join(b['lingering'])}" if b["lingering"] else ""))
    return b["within"] and not bad and not b["lingering"], detail


def ensure_agy_signin_guard(dest=None):
    """Register router-signin-guard in agy's global hooks.json (no-op unless ROUTER_WORKER is set)."""
    py = str(Path(sys.executable).resolve())
    hook_script = str(Path(dest or HOME) / "bin" / "signin_hook.py")
    AGY_GLOBAL_HOOKS.parent.mkdir(parents=True, exist_ok=True)
    existing_hooks = load(AGY_GLOBAL_HOOKS, {})
    if not isinstance(existing_hooks, dict):
        existing_hooks = {}
    existing_hooks["router-signin-guard"] = {
        "PreToolUse": [
            {
                "matcher": "run_command|call_mcp_tool|mcp_.*",
                "hooks": [
                    {
                        "type": "command",
                        "command": f"{quote_arg(py)} -I -S {quote_arg(hook_script)}",
                        "timeout": 10,
                    }
                ],
            }
        ]
    }
    save(AGY_GLOBAL_HOOKS, existing_hooks)
    return AGY_GLOBAL_HOOKS


def cmd_install(a):
    if not (HOME / "ROUTER.md").exists():
        sys.exit("Run install from the source folder, the one with ROUTER.md.")
    dest = Path(a.dest).expanduser().resolve()
    if dest == HOME:
        sys.exit("The install folder must differ from the source folder.")
    for src, rel in SOURCE_FILES.items():
        (dest / rel).parent.mkdir(parents=True, exist_ok=True)
        if rel.startswith(("config/agy-rules/", "config/agy-skills/")) and rel.endswith(".md"):
            _write_utf8_lf(dest / rel, render_agy_doc(read(HOME / src), dest_home=dest))
        else:
            shutil.copy2(HOME / src, dest / rel)
    (dest / "start-router.command").chmod(0o755)
    (dest / "bin" / "signin_browser.py").chmod(0o755)  # run as $BROWSER, so it must be executable
    (dest / "bin" / "agy_statusline.py").chmod(0o755)
    (dest / "bin" / "agy_shims" / "git").chmod(0o755)
    (dest / "bin" / "agy_shims" / "outcap").chmod(0o755)
    (dest / "bin" / "agy_shims" / "outcap.py").chmod(0o755)
    # drop installed copies of rules/skills the source no longer ships, so drift repair never re-installs them.
    for sub, pat in (("agy-rules", "*.md"), ("agy-skills", "*/SKILL.md")):
        keep = {p.relative_to(HOME / "config" / sub) for p in (HOME / "config" / sub).glob(pat)}
        for p in (dest / "config" / sub).glob(pat):
            if p.relative_to(dest / "config" / sub) not in keep:
                p.unlink()
                print(f"removed stale installed copy: {p}")
    for msg in agy_install_rules_and_skills(dest):
        print(msg)
    b = agy_rules_budget(cwd=dest)
    print(f"agy rules budget: ~{b['tokens']} of {b['budget']} tokens for the router folder; critical rules inline: "
          f"{'yes' if b['inline_ok'] else 'NO'}")
    # Remove legacy @CLAUDE.md pointer rule in dest so agy loads AGENTS.md cleanly without duplicate instructions
    legacy_ptr = dest / ".agents" / "rules" / "project.md"
    if legacy_ptr.exists() and "@CLAUDE.md" in read(legacy_ptr):
        legacy_ptr.unlink()
        print(f"removed legacy pointer rule: {legacy_ptr}")
    ensure_agy_signin_guard(dest)
    print(f"agy global signin guard installed: {AGY_GLOBAL_HOOKS}")
    if app_installed("iTerm"):
        dp = ensure_iterm_worker_profiles()
        if dp:
            print(f"iTerm2 worker dynamic profiles installed: {dp}")
    STATE.mkdir(exist_ok=True)
    write(STATE / "install_path", f"{dest}\n")
    print(f"Installed to {dest}.")
    if (dest / "config" / "router.json").exists():
        setup_entry = dest / "bin" / "_rc.py"
        if not setup_entry.is_file():
            setup_entry = dest / "bin" / "routerctl.py"
        subprocess.call([sys.executable, str(setup_entry), "setup", "--yes"])
        print("The daemon reloads by itself. Restart the router session if AGENTS.md or ROUTER.md changed.")
    else:
        print(f"Next: run {dest / 'start-router.command'} to answer the setup questions.")


# ---- agy: send a task to the Gemini agent CLI and supervise it ----
# `agy run` starts agy in print mode with stream-json output, saves every event to a run folder the operator can
# browse to, opens a Terminal window that shows the steps live in readable form (`agy watch`), stops agy when it
# writes nothing for --idle seconds or runs past --timeout, and prints the result as JSON for the worker to check.
# the operator watches agy in agy's own interactive console: the worker's agy window runs `agy -i` for each
# run (agy_console), and the runner follows agy's own conversation log for the result (agy_run_console). That log has
# what agy's stream-json leaves out (its thinking, its messages, what each step is for, full tool output), so the
# print-mode path (no console: Windows, or the console did not open) reads it too, and transcript.txt shows it.
AGY = Path(os.environ.get("ROUTER_AGY") or Path.home() / ".local" / "bin" / "agy")
AGY_HOME = Path(os.environ.get("ROUTER_AGY_HOME") or Path.home() / ".gemini" / "antigravity-cli")  # agy's own data
AGY_OUT_LINES = 80  # lines of each tool's output the console shows; all of it is kept in events.jsonl
AGY_AUTO_COMPACT_PCT = 50  # standing rule: every worker window auto-compacts via /compact at 50% context usage


def agy_worker_auto_compact_pct():
    """Return the worker auto-compaction percentage threshold (default 50; 0 disables via ROUTER_AGY_AUTO_COMPACT_PCT=0)."""
    raw = str(os.environ.get("ROUTER_AGY_AUTO_COMPACT_PCT") or "").strip().rstrip("%")
    if not raw:
        return AGY_AUTO_COMPACT_PCT
    try:
        val = int(round(float(raw)))
    except ValueError:
        return AGY_AUTO_COMPACT_PCT
    if val <= 0:
        return 0
    return max(1, min(100, val))


def agy_context_window_size(model_id):
    """Context window size in tokens for an agy model ID (matching bin/agy_statusline.py)."""
    low = str(model_id or "").strip().lower()
    if "[1m]" in low or "1m" in low:
        return 1_000_000
    if any(tok in low for tok in ("gemini", "orchestrator", "neon", "carbon", "hydrogen")):
        return 1_000_000
    return 200_000


def agy_entry_context_usage(entry, fallback_model=""):
    """Extract {used, size, pct, model} from a PLANNER_RESPONSE/assistant transcript entry, or None."""
    if not isinstance(entry, dict):
        return None
    if entry.get("event") == "agy_log":
        entry = entry.get("entry") or {}
        if not isinstance(entry, dict):
            return None
    typ = entry.get("type")
    if typ == "PLANNER_RESPONSE":
        usage = entry.get("usage") if isinstance(entry.get("usage"), dict) else {}
        in_tok = int(entry.get("input_tokens") or usage.get("input_tokens") or 0)
        cr_tok = int(
            entry.get("cache_read_tokens")
            or entry.get("cache_read_input_tokens")
            or usage.get("cache_read_tokens")
            or usage.get("cache_read_input_tokens")
            or 0
        )
        cw_tok = int(
            entry.get("cache_write_tokens")
            or entry.get("cache_creation_input_tokens")
            or usage.get("cache_write_tokens")
            or usage.get("cache_creation_input_tokens")
            or 0
        )
        model = str(entry.get("model") or fallback_model or "").strip()
    elif typ == "assistant":
        msg = entry.get("message") if isinstance(entry.get("message"), dict) else entry
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else entry.get("usage")
        if not isinstance(usage, dict):
            return None
        in_tok = int(usage.get("input_tokens") or 0)
        cr_tok = int(usage.get("cache_read_input_tokens") or usage.get("cache_read_tokens") or 0)
        cw_tok = int(usage.get("cache_creation_input_tokens") or usage.get("cache_write_tokens") or 0)
        model = str(msg.get("model") or entry.get("model") or fallback_model or "").strip()
    else:
        return None
    ctx_used = in_tok + cr_tok + cw_tok
    if ctx_used <= 0:
        return None
    ctx_size = agy_context_window_size(model)
    ctx_pct = (100.0 * ctx_used / ctx_size) if ctx_size > 0 else 0.0
    return {"used": ctx_used, "size": ctx_size, "pct": round(ctx_pct, 2), "model": model}


def _agy_unwrap_user_request(text):
    """Strip agy's <USER_REQUEST>...</USER_REQUEST> envelope from transcript USER_INPUT text."""
    s = str(text or "").strip()
    m = re.match(r"^<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", s, re.S)
    return m.group(1).strip() if m else s


def _agy_is_compact_command(text):
    """True when text begins with a /compact slash command (bare or with follow-up instructions)."""
    body = _agy_unwrap_user_request(text)
    return bool(re.match(r"^/compact(?:\s|$)", body, re.I))


def _agy_is_bare_compact_command(text):
    """True when text is a bare /compact command with no follow-up prompt text."""
    body = _agy_unwrap_user_request(text)
    return bool(re.fullmatch(r"/compact", body, re.I))


class AgyAutoCompactTracker:
    """Tracks live worker context usage and arms turn-boundary /compact without compacting in a loop.

    - Arms initially (`armed=True`).
    - When `ctx_pct >= threshold_pct` while `armed`, `should_compact()` returns True.
    - Triggering `/compact` (`prepare_resume_prompt` / `mark_triggered`), observing a `/compact` USER_INPUT,
      or observing a native `CHECKPOINT` disarms the tracker (`armed=False`).
    - Re-arms only after a later `PLANNER_RESPONSE` reports `ctx_pct < threshold_pct` (context dropped below
      threshold), preventing repeated compaction loops if post-compaction context remains >= threshold.
    """

    def __init__(self, threshold_pct=None, fallback_model=""):
        pct = agy_worker_auto_compact_pct() if threshold_pct is None else threshold_pct
        self.threshold_pct = max(0.0, float(pct or 0))
        self.fallback_model = str(fallback_model or "").strip()
        self.last_model = self.fallback_model
        self.ctx_used = 0
        self.ctx_size = 0
        self.ctx_pct = 0.0
        self.armed = True
        self.compactions = 0
        self.last_step = -1
        self.last_compact_step = -1

    def observe(self, entry):
        if not isinstance(entry, dict):
            return ""
        if entry.get("event") == "agy_log":
            entry = entry.get("entry") or {}
            if not isinstance(entry, dict):
                return ""
        idx = entry.get("step_index")
        if isinstance(idx, int):
            self.last_step = max(self.last_step, idx)
        typ = str(entry.get("type") or "")
        if typ == "CHECKPOINT":
            self.armed = False
            self.compactions += 1
            self.last_compact_step = idx if isinstance(idx, int) else self.last_step
            return "checkpoint"
        if typ == "USER_INPUT":
            if _agy_is_compact_command(entry.get("content") or ""):
                self.armed = False
                self.last_compact_step = idx if isinstance(idx, int) else self.last_step
                return "compact_input"
            return ""
        u = agy_entry_context_usage(entry, fallback_model=self.last_model or self.fallback_model)
        if not u:
            return ""
        self.ctx_used = u["used"]
        self.ctx_size = u["size"]
        self.ctx_pct = u["pct"]
        if u["model"]:
            self.last_model = u["model"]
        if self.threshold_pct > 0 and self.ctx_pct < self.threshold_pct:
            self.armed = True
        return "usage"

    def should_compact(self):
        return self.threshold_pct > 0 and self.armed and self.ctx_pct >= self.threshold_pct

    def mark_triggered(self):
        self.armed = False
        self.compactions += 1
        self.last_compact_step = self.last_step

    def prepare_resume_prompt(self, text):
        """Wrap a turn-boundary resume prompt with `/compact ` when context >= threshold and armed.
        Returns (prompt_text, compacted_bool)."""
        raw = str(text or "")
        stripped = raw.lstrip()
        if _agy_is_compact_command(stripped):
            self.mark_triggered()
            return raw, False
        if not self.should_compact():
            return raw, False
        if stripped.startswith("/"):
            return raw, False
        self.mark_triggered()
        return (f"/compact {stripped}" if stripped else "/compact"), True


def agy_conversation_compact_tracker(conversation_id, fallback_model="", threshold_pct=None):
    """Build an AgyAutoCompactTracker from an existing conversation's saved transcript."""
    tracker = AgyAutoCompactTracker(threshold_pct=threshold_pct, fallback_model=fallback_model)
    cid = str(conversation_id or "").strip()
    if not cid:
        return tracker
    logs_dir = AGY_HOME / "brain" / cid / ".system_generated" / "logs"
    log_path = next((logs_dir / fn for fn in ("transcript_full.jsonl", "transcript.jsonl") if (logs_dir / fn).is_file()), None)
    if not log_path:
        return tracker
    for line in read(log_path).splitlines():
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        tracker.observe(obj)
    return tracker
AGY_RUNS = HOME / "agy-runs"  # visible: no part of the path starts with a dot
AGY_EXIT = {"SUCCESS": 0, "HUNG": 3, "TIMEOUT": 4, "STALLED": 6, "CRASHED": 7}
AGY_HEALTH_INTERVAL = float(os.environ.get("ROUTER_AGY_HEALTH_INTERVAL") or 5)  # live health.json heartbeat cadence
AGY_HEALTH_STALE = float(os.environ.get("ROUTER_AGY_HEALTH_STALE") or 90)  # daemon warns if runner heartbeat stalls this long
AGY_STALL_REPEAT = int(os.environ.get("ROUTER_AGY_STALL_REPEAT") or 6)  # identical failing tool call streak -> STALLED
AGY_STALL_WARN = max(2, int(os.environ.get("ROUTER_AGY_STALL_WARN") or 3))  # early health warning streak
AGY_CHILD_IDLE_MULT = float(os.environ.get("ROUTER_AGY_CHILD_IDLE_MULT") or 10)  # live child process idle multiplier
AGY_STREAM_IDLE_MULT = float(os.environ.get("ROUTER_AGY_STREAM_IDLE_MULT") or 3)  # bounded cap when conv DB shows active model streaming
AGY_DEAD_GRACE = float(os.environ.get("ROUTER_AGY_DEAD_GRACE") or 5)  # seconds after agy.pid disappears without agy.exit before CRASHED
AGY_SILENT_STALL = float(os.environ.get("ROUTER_AGY_SILENT_STALL") or 210)  # zero new events AND zero new bg log bytes -> STALL alert
AGY_STALL_REPEAT_INTERVAL = float(os.environ.get("ROUTER_AGY_STALL_REPEAT_INTERVAL") or 300)  # min seconds between repeated STALL alerts for same task
AGY_HOLD = 900  # seconds a replay window (a run folder's watch.command) stays open after the run, unless Return
# a window Terminal opened whose shell has not run the watch yet is waited for this long, not given up on
# after 10 s (on 2026-12-04 at 15:12 both windows' shells took about 2 min 40 s to run it, so agy ran headless).
AGY_WINDOW_WAIT = float(os.environ.get("ROUTER_AGY_WINDOW_WAIT") or 300)
AGY_LINGER = float(os.environ.get("ROUTER_AGY_LINGER") or DONE_CLOSE)  # worker agy tab auto-close grace
# after its last run finishes DONE (and is acknowledged/seen) with no active turn/follow-up (defaults to DONE_CLOSE, 120s)
AGY_UNSEEN_LINGER = float(
    os.environ.get("ROUTER_AGY_UNSEEN_LINGER")
    or (AGY_LINGER if os.environ.get("ROUTER_AGY_LINGER") else max(600.0, AGY_LINGER))
)  # keep unacknowledged flashing DONE/FAILED tabs open longer (default 600s) so the operator never misses the flash


def _linger_words(secs):
    secs = float(secs)
    if secs >= 60 and abs(secs % 60) < 0.01:
        mins = int(round(secs // 60))
        return f"{mins} minute{'s' * (mins != 1)}"
    return f"{int(round(secs))} second{'s' * (int(round(secs)) != 1)}"
AGY_WINS = STATE / "agy-windows"  # one live agy window per worker; <worker>.json holds its watch and runs
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
DIM, BOLD, RED, GREEN, CYAN, YELLOW, RESET = ("\x1b[2m", "\x1b[1m", "\x1b[31m", "\x1b[32m", "\x1b[36m", "\x1b[33m",
                                              "\x1b[0m")


def agy_params(info):
    """A tool call's parameters in one short line: the command it runs, or the main argument."""
    params = (info or {}).get("parameters") or {}
    for key in ("CommandLine", "Path", "AbsolutePath", "DirectoryPath", "SearchPath", "TargetFile", "Url", "Query"):
        if params.get(key):
            return str(params[key])
    return clip(json.dumps(params, ensure_ascii=False), 300) if params else ""


def agy_output(text, max_lines=AGY_OUT_LINES):
    """A tool's output, without agy's timestamp header, cut to max_lines."""
    lines = [l for l in str(text).replace("\r\n", "\n").replace("\r", "\n").rstrip().split("\n")
             if not l.startswith(("Created At:", "Completed At:"))]
    while lines and not lines[0].strip():
        lines.pop(0)
    shown = lines[:max_lines]
    more = f"\n  {DIM}… {len(lines) - max_lines} more lines in events.jsonl{RESET}" if len(lines) > max_lines else ""
    return "".join(f"  {DIM}│{RESET} {l}\n" for l in shown) + more + ("\n" if more else "")


def agy_normalize_plan(steps):
    """Normalize an update_steps `steps` list into clean {title, status} dicts."""
    if not isinstance(steps, list):
        return []
    plan = []
    for s in steps:
        if not isinstance(s, dict):
            continue
        title = " ".join(str(s.get("title") or "").split())
        if not title:
            continue
        plan.append({"title": title, "status": str(s.get("status") or "pending").strip().lower()})
    return plan


def agy_format_plan(plan):
    """Format an update_steps checklist with SGR colors only (safe for both terminal and transcript.txt)."""
    if not plan:
        return ""
    marks = {"done": f"{GREEN}✔", "in_progress": f"{YELLOW}▶", "skipped": f"{DIM}–", "failed": f"{RED}✘"}
    return f"  {BOLD}📋 agy's plan:{RESET}\n" + "".join(
        f"    {marks.get(s['status'], '☐')} {s['title']}{RESET}\n" for s in plan)


def _agy_display_width(text):
    w = 0
    for ch in text:
        if ch in ("\ufe0e", "\ufe0f", "\u200d") or unicodedata.combining(ch):
            continue
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def _agy_clip_width(text, max_cols):
    if max_cols <= 1:
        return ""
    if _agy_display_width(text) <= max_cols:
        return text
    out, w, limit = [], 0, max_cols - 1
    for ch in text:
        if ch in ("\ufe0e", "\ufe0f", "\u200d") or unicodedata.combining(ch):
            if out:
                out.append(ch)
            continue
        cw = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if w + cw > limit:
            break
        out.append(ch)
        w += cw
    return "".join(out).rstrip() + "…"


def agy_format_pinned_lines(plan, width=80, max_items=7, task=""):
    """Format a compact, width-safe pinned step checklist for a live terminal footer."""
    plan = agy_normalize_plan(plan)
    if not plan:
        return []
    cols = max(24, int(width or 80) - 2)
    total = len(plan)
    done = sum(1 for s in plan if s["status"] == "done")
    skipped = sum(1 for s in plan if s["status"] == "skipped")
    failed = sum(1 for s in plan if s["status"] == "failed")
    extras = ([f"{skipped} skipped"] if skipped else []) + ([f"{failed} failed"] if failed else [])
    suffix = f" · {', '.join(extras)}" if extras else ""
    prefix = f"📋 Task {task} steps" if task else "📋 Steps"
    hdr_plain = f"{prefix} ({done}/{total} done{suffix})"
    bar_len = max(0, cols - _agy_display_width(hdr_plain) - 4)
    hdr_rule = f" {'─' * bar_len}" if bar_len >= 2 else ""
    lines = [f"{DIM}──{RESET} {BOLD}{CYAN}{_agy_clip_width(hdr_plain, cols - 3)}{RESET}{DIM}{hdr_rule}{RESET}"]

    start, end = 0, total
    if total > max_items:
        focus = next((i for i, s in enumerate(plan) if s["status"] == "in_progress"), None)
        if focus is None:
            focus = next((i for i, s in enumerate(plan) if s["status"] == "pending"), total - 1)
        start = max(0, min(focus - max_items // 2, total - max_items))
        end = min(total, start + max_items)
        if start > 0 and end < total and max_items >= 3:
            end -= 2
            if focus >= end:
                start += 1
                end += 1
        elif start > 0 and max_items >= 2:
            start += 1
        elif end < total and max_items >= 2:
            end -= 1

    if start > 0:
        lines.append(f"  {DIM}⋮ {start} earlier{RESET}")
    marks = {
        "done": (f"{GREEN}✔{RESET}", DIM),
        "in_progress": (f"{YELLOW}{BOLD}▶{RESET}", BOLD),
        "skipped": (f"{DIM}–{RESET}", DIM),
        "failed": (f"{RED}✘{RESET}", RED),
    }
    for s in plan[start:end]:
        mark, style = marks.get(s["status"], ("☐", ""))
        lines.append(f"  {mark} {style}{_agy_clip_width(s['title'], cols - 5)}{RESET}")
    if end < total:
        lines.append(f"  {DIM}⋮ {total - end} more{RESET}")
    return lines


class AgyStepPanel:
    """pinned bottom checklist footer for live TTY `agy_show` windows using VT100 DECSTBM scroll
    regions (`\x1b[1;<bottom>r`). Tool output scrolls inside rows 1..bottom (preserving native terminal
    scrollback) while the live step checklist stays visible at the bottom at all times. Never writes to
    transcript.txt and becomes a no-op on non-TTY streams or tiny terminals."""

    def __init__(self, stream=None, get_size=None, enabled=None, task=""):
        self.stream = sys.stdout if stream is None else stream
        self.get_size = get_size or (lambda: shutil.get_terminal_size((80, 24)))
        if enabled is None:
            is_tty = bool(hasattr(self.stream, "isatty") and self.stream.isatty())
            self.enabled = bool(not QUIET and is_tty)
        else:
            self.enabled = bool(enabled)
        self.task = str(task or "").strip()
        self.plan = []
        self.height = 0
        self.cols = 80
        self.rows = 24
        self._resized = False
        self._old_winch = None

    def install_resize_handler(self):
        if not self.enabled or not hasattr(signal, "SIGWINCH"):
            return
        try:
            def _on_winch(_sig, _frame):
                self._resized = True
            self._old_winch = signal.signal(signal.SIGWINCH, _on_winch)
        except ValueError:
            self._old_winch = None

    def restore_resize_handler(self):
        if self._old_winch is not None and hasattr(signal, "SIGWINCH"):
            try:
                signal.signal(signal.SIGWINCH, self._old_winch)
            except ValueError:
                pass
            self._old_winch = None

    def _dims(self):
        sz = self.get_size()
        return int(sz[0]), int(sz[1])

    def update(self, plan):
        self.plan = agy_normalize_plan(plan)
        if self.enabled and self.plan:
            self.redraw()

    def tick(self):
        if not self.enabled:
            return
        if not self._resized and self.height > 0:
            cols, rows = self._dims()
            if (cols, rows) != (self.cols, self.rows):
                self._resized = True
        if self._resized:
            self._resized = False
            if self.plan:
                self.redraw()

    def write(self, text):
        if not text:
            return
        if self.enabled:
            self.tick()
        self.stream.write(text)

    def redraw(self):
        if not self.enabled or not self.plan:
            return
        cols, rows = self._dims()
        self.cols, self.rows = cols, rows
        if rows < 8 or cols < 24:
            if self.height > 0:
                self.stream.write("\x1b[r")
                self.stream.flush()
                self.height = 0
            return
        max_items = min(7, max(2, rows - 6))
        lines = agy_format_pinned_lines(self.plan, width=cols, max_items=max_items, task=self.task)
        new_h = min(len(lines), max(2, rows - 4))
        lines = lines[:new_h]
        scroll_bottom = rows - new_h
        buf = []
        if new_h > self.height:
            delta = new_h - self.height
            buf.append("\n" * delta + f"\x1b[{delta}A")
        buf.append("\x1b7")
        if new_h < self.height:
            for r in range(rows - self.height + 1, scroll_bottom + 1):
                buf.append(f"\x1b[{r};1H\x1b[2K")
        buf.append(f"\x1b[1;{scroll_bottom}r")
        for i, line in enumerate(lines):
            buf.append(f"\x1b[{scroll_bottom + 1 + i};1H\x1b[2K{line}")
        buf.append("\x1b8")
        self.stream.write("".join(buf))
        self.stream.flush()
        self.height = new_h

    def close(self):
        try:
            if self.enabled and self.height > 0:
                _, rows = self._dims()
                self.stream.write(f"\x1b[r\x1b[{rows};1H\n")
                self.stream.flush()
                self.height = 0
        finally:
            self.restore_resize_handler()


def _pop_log_call(calls_list, content=""):
    """Pop the matching pending tool call for a GENERIC log step, handling parallel update_steps 'OK' arriving first."""
    if not calls_list:
        return {}
    lines = [l for l in str(content or "").replace("\r\n", "\n").splitlines()
             if not l.startswith(("Created At:", "Completed At:"))]
    body = "\n".join(lines).strip()
    if body == "OK" and isinstance(calls_list[0], dict) and calls_list[0].get("name") != "update_steps":
        us_idx = next((i for i, tc in enumerate(calls_list)
                       if isinstance(tc, dict) and tc.get("name") == "update_steps"), None)
        if us_idx is not None:
            return calls_list.pop(us_idx)
    return calls_list.pop(0)


def agy_render(ev, st):
    """One stream-json event as readable text for the window and transcript.txt. st carries the open text stream."""
    out = []

    def end_stream():
        if st.get("stream"):
            out.append("\n")
            st["stream"] = ""

    kind = ev.get("event")
    if kind == "init":
        init = ev.get("init") or {}
        out.append(f"{DIM}agy started · conversation {ev.get('conversation_id', '?')} · folder {init.get('cwd', '?')}"
                   f" · permissions {init.get('permission_mode', '?')}{RESET}\n")
    elif kind == "step_update":
        su = ev.get("step_update") or {}
        stype, state = su.get("step_type", ""), su.get("state", "")
        idx = su.get("step_index")
        for key, val in su.items():  # thinking text, when agy sends it
            if "thinking" in key and isinstance(val, str) and val:
                if st.get("stream") != "think":
                    end_stream()
                    out.append(f"\n{DIM}💭 ")
                    st["stream"] = "think"
                out.append(f"{DIM}{val}{RESET}")
        if (su.get("text_delta") and idx not in st.setdefault("texted", set())
                and (st.get("stream") == "text" or su["text_delta"].strip())):
            if st.get("stream") != "text":
                end_stream()
                out.append(f"\n{BOLD}💬 agy:{RESET} ")
                st["stream"] = "text"
            out.append(su["text_delta"])
            st["said"] = st["streamed"] = True
            st.setdefault("streamed_steps", set()).add(idx)
        if stype == "tool":
            info = su.get("tool_info") or {}
            name = su.get("tool_name") or info.get("name") or "tool"
            plan_step = name == "update_steps"  # its checklist is shown instead of its parameters and output
            label = name if plan_step else f"{name} {clip(agy_params(info), 120)}".strip()
            if plan_step:
                st.setdefault("shown_out", set()).add(idx)
            if state == "ACTIVE":
                end_stream()
                st.setdefault("labels", {})[idx] = label
                out.append(f"\n{CYAN}▶ {name}{RESET} {'' if plan_step else agy_params(info)}\n")
                plan = agy_normalize_plan((info.get("parameters") or {}).get("steps")) if name == "update_steps" else []
                if plan:  # agy's checklist for the task, as it updates it
                    if st.get("plan_from_log") and st.get("plan") == plan:
                        st["plan_from_log"] = False
                    else:
                        st["plan"] = plan
                        st["plan_seq"] = st.get("plan_seq", 0) + 1
                        st["plan_from_log"] = False
                        out.append(agy_format_plan(plan))
            elif state == "DONE":
                end_stream()
                if "output" in info:
                    if not st.get("log") and idx not in st.setdefault("shown_out", set()):
                        st["shown_out"].add(idx)
                        out.append(agy_output(info["output"]))
                    elif idx in st.get("log_running", set()):  # agy's log has only its output so far
                        st.setdefault("shown_out", set()).add(idx)
                        out.append(f"  {DIM}{label}, final output:{RESET}\n" + agy_output(info["output"]))
                    elif idx not in st.get("shown_out", set()):  # agy's log brings the full output; else at the next step
                        st.setdefault("pending", {})[idx] = info["output"]
                out.append(f"  {DIM}✓ {name} done in {su.get('duration_seconds', 0):.1f} s{RESET}\n")
            elif state:
                end_stream()
                out.append(f"  {YELLOW}[{state}] {name} {agy_params(info)}{RESET}\n")
        elif stype == "agent_response" and state == "DONE":
            end_stream()
            u = su.get("usage") or {}
            if u:
                out.append(f"{DIM}  · agy model step {idx}: {su.get('duration_seconds', 0):.1f} s, "
                           f"{u.get('output_tokens', 0):,} output and {u.get('thinking_tokens', 0):,} thinking tokens"
                           f"{RESET}\n")
        elif state and state not in ("ACTIVE", "DONE"):
            end_stream()
            out.append(f"{YELLOW}[{state}] {stype}{RESET}\n")
        for key in ("error", "error_message"):
            if su.get(key):
                end_stream()
                out.append(f"{RED}error: {su[key]}{RESET}\n")
    elif kind == "agy_log_open":
        end_stream()
        st["log"] = True
        out.append(f"{DIM}Showing agy's own conversation log as well: its thinking, its messages, what each step is "
                   f"for and each tool's output ({ev.get('path', '')}){RESET}\n")
    elif kind == "agy_log":
        out.append(agy_render_log(ev.get("entry") or {}, st, end_stream))
    elif kind == "result":
        end_stream()
        out.append(agy_flush_pending(st))
        r = ev.get("result") or {}
        st["result"] = r
        if r.get("response"):
            if not st.get("said"):
                out.append(f"\n{BOLD}💬 agy:{RESET} {r['response'].rstrip()}\n")
            elif r.get("final_report") and r["response"].strip() != st.get("last_said", ""):
                out.append(f"\n{BOLD}📄 final report:{RESET}\n{r['response'].rstrip()}\n")
        ok = r.get("status") == "SUCCESS"
        tokens = (r.get("usage") or {}).get("total_tokens", 0)
        out.append(f"\n{GREEN if ok else RED}{'✅' if ok else '❌'} agy result: {r.get('status', '?')} · "
                   f"turn {r.get('num_turns', '?')} of this conversation · {tokens:,} tokens so far{RESET}\n")
    elif kind == "waiting":
        end_stream()
        out.append(f"\n{YELLOW}⏸ agy waits on the operator ({ev.get('why', '')}): item "
                   f"{', '.join(map(str, ev.get('items') or []))}. The run stays open.{RESET}\n")
    elif kind == "resume":
        end_stream()
        out.append(f"\n{CYAN}▶ agy carries on in this run ({ev.get('why', '')}):{RESET} {clip(ev.get('prompt', ''), 300)}\n")
    elif kind == "auto_compact":
        end_stream()
        out.append(f"\n{CYAN}🗜 auto-compact triggered at {ev.get('ctx_pct', '?')}% "
                   f"(threshold {ev.get('threshold_pct', AGY_AUTO_COMPACT_PCT)}%, {ev.get('why', '')}){RESET}\n")
    elif kind == "runner_end":
        end_stream()
        out.append(agy_flush_pending(st))
        if ev.get("status") not in ("SUCCESS", (st.get("result") or {}).get("status")):
            out.append(f"\n{RED}❌ {ev.get('note') or ev.get('status')}{RESET}\n")
    else:
        end_stream()
        out.append(f"{DIM}· {kind}: {clip(json.dumps(ev, ensure_ascii=False), 200)}{RESET}\n")
    return "".join(out)


def agy_flush_pending(st):
    """Tool output agy's log did not bring (for example a command that finished after agy moved on), from the stream."""
    out = []
    for idx, text in sorted((st.pop("pending", None) or {}).items(), key=lambda kv: kv[0] or 0):
        if idx not in st.setdefault("shown_out", set()):
            st["shown_out"].add(idx)
            out.append(f"  {DIM}{st.get('labels', {}).get(idx, 'step ' + str(idx))}, output:{RESET}\n"
                       + agy_output(text))
    return "".join(out)


def agy_render_log(e, st, end_stream):
    """One step from agy's own conversation log: its thinking and message, what each next step is for,
    a tool's full output, a system note. The prompt (USER_INPUT) is shown at the top of the run already."""
    out, idx, typ, status = [], e.get("step_index"), e.get("type", ""), e.get("status", "")
    end_stream()
    if typ == "PLANNER_RESPONSE":
        out.append(agy_flush_pending(st))
        if str(e.get("thinking") or "").strip():
            out.append(f"\n{DIM}💭 agy thinks:\n" + "".join(f"   {l}\n" for l in str(e["thinking"]).strip().split("\n"))
                       + RESET)
        if str(e.get("content") or "").strip() and idx not in st.get("streamed_steps", set()):
            st.setdefault("texted", set()).add(idx)
            st["said"] = True
            st["last_said"] = str(e["content"]).strip()
            out.append(f"\n{BOLD}💬 agy:{RESET} {str(e['content']).rstrip()}\n")
        calls = [c for c in e.get("tool_calls") or [] if isinstance(c, dict)]
        if calls:
            st.setdefault("log_calls", []).extend(calls)
            other_calls = []
            for c in calls:
                if c.get("name") == "update_steps":
                    plan = agy_normalize_plan((c.get("args") or {}).get("steps"))
                    if plan:
                        st["plan"] = plan
                        st["plan_seq"] = st.get("plan_seq", 0) + 1
                        st["plan_from_log"] = True
                        out.append(agy_format_plan(plan))
                else:
                    other_calls.append(c)
            if other_calls:
                out.append(f"{BOLD}Next:{RESET}\n")
                for c in other_calls:
                    args = c.get("args") or {}
                    what = str(args.get("toolSummary") or "").strip().strip('"')
                    out.append(f"  {CYAN}•{RESET} {what or c.get('name', 'step')} {DIM}({c.get('name', '')}){RESET}\n")
    elif typ == "GENERIC":
        c = _pop_log_call(st.setdefault("log_calls", []), e.get("content", ""))
        c_name = c.get("name", "") if isinstance(c, dict) else ""
        if c_name == "update_steps" or str(st.get("labels", {}).get(idx, "")).startswith("update_steps"):
            st.setdefault("shown_out", set()).add(idx)
            st.get("pending", {}).pop(idx, None)
            return "".join(out)
        if idx not in st.setdefault("labels", {}) and c_name:
            c_args = (c.get("args") or {}) if isinstance(c, dict) else {}
            info = {"parameters": {k: v for k, v in c_args.items() if k != "toolSummary"}}
            st["labels"][idx] = f"{c_name} {clip(agy_params(info), 120)}".strip()
        if st.get("log") and idx not in st.setdefault("shown_out", set()):
            label = st.get("labels", {}).get(idx, f"step {idx}")
            if status == "RUNNING":  # agy moved on while it runs; the stream brings its final output
                st.setdefault("log_running", set()).add(idx)
                out.append(f"  {DIM}{label}, still running, output so far:{RESET}\n" + agy_output(e.get("content", "")))
            else:
                st["shown_out"].add(idx)
                st.get("pending", {}).pop(idx, None)
                out.append(f"  {DIM}{label}, output:{RESET}\n" + agy_output(e.get("content", "")))
    elif typ == "CHECKPOINT":
        out.append(f"\n{CYAN}🗜 conversation compacted (checkpoint){RESET}\n")
    elif typ == "SYSTEM_MESSAGE" and str(e.get("content") or "").strip():
        lines = str(e["content"]).strip().split("\n")
        out.append(f"{DIM}⚙ note to agy: " + "\n   ".join(lines[:8]) + (f"\n   … {len(lines) - 8} more lines"
                                                                       if len(lines) > 8 else "") + f"{RESET}\n")
    return "".join(out)


class AgyLog:
    """agy's own conversation log for one conversation, read as it grows. Each step is written once, as it
    ends (or as agy moves on while a command keeps running). Steps already there when a follow-up starts belong to
    earlier runs and are skipped."""

    def __init__(self, cid=""):
        self.path, self.pos, self.buf, self.seen, self.opened = None, 0, "", set(), False
        if cid:
            self.attach(cid)
            self.poll()
            self.opened = False

    def attach(self, cid):
        if not self.path and cid:
            self.path = AGY_HOME / "brain" / cid / ".system_generated" / "logs" / "transcript_full.jsonl"

    def poll(self):
        """The new steps, in order."""
        try:
            if not self.path or not self.path.exists():
                return []
            if self.path.stat().st_size < self.pos:  # rewritten: read it again; steps seen are skipped
                self.pos, self.buf = 0, ""
            with open(self.path, encoding="utf-8", errors="replace") as f:
                f.seek(self.pos)
                chunk = f.read()
                self.pos = f.tell()
        except OSError:
            return []
        *whole, self.buf = (self.buf + chunk).split("\n")
        new = []
        for line in whole:
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if isinstance(e, dict) and e.get("step_index") not in self.seen:
                self.seen.add(e.get("step_index"))
                new.append(e)
        self.opened = self.opened or bool(new)
        return new


def pid_alive(pid):
    """True while process pid runs. On Windows os.kill(pid, 0) would send Ctrl+C, so check the process handle."""
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return False
    if p <= 0:
        return False
    try:
        return os.kill(p, 0) or True
    except OSError:
        return False


def agy_owner():
    """(key, pid) of the agy window this run belongs to: the worker's name, and the pid of the claude
    session the run comes from, found up the process tree (0 when the run comes from a plain shell)."""
    pid, procs = 0, {}
    for line in run("ps", "-axww", "-o", "pid=,ppid=,command=")[1].splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
            procs[int(parts[0])] = (int(parts[1]), Path(parts[2].split()[0]).name)
    p, seen = os.getppid(), set()
    while p > 1 and p in procs and p not in seen:
        seen.add(p)
        if procs[p][1] == "claude":
            pid = p
            break
        p = procs[p][0]
    if os.environ.get("ROUTER_AGY_DIRECT"):  # a run the router started; no session owns its window
        pid = 0
    return slug(os.environ.get("ROUTER_WORKER") or (f"session-{pid}" if pid else "shell")), pid


@contextmanager
def agy_win_lock(key):
    AGY_WINS.mkdir(parents=True, exist_ok=True)
    with open(AGY_WINS / f"{key}.lock", "a+") as f:
        acquire(f)
        try:
            yield
        finally:
            release(f)


def agy_terminal():
    try:
        term = cfg().get("worker_terminal") or ""
    except (OSError, ValueError):
        term = ""
    if term:
        if term.startswith("iTerm") and not app_installed(term):
            return "Terminal"
        return term
    return default_worker_terminal()


def agy_listed(tty, terminal):
    """The window/tab on tty is in the terminal's live session list. One Apple event: a loop over windows fails
    whole when one closes or opens meanwhile."""
    if QUIET:  # selftest: the window's watch runs without a window; its process being alive is enough
        return True
    if not tty.startswith("/dev/"):
        return False
    if terminal.startswith("iTerm"):
        return tty in terminal_ttys(terminal)
    app = _safe_as_app(terminal)
    return tty in re.split(r"[,\s]+", run("osascript", "-e", f'tell application "{app}" to get tty of '
                                                              "every tab of every window")[1])


def terminal_ttys(terminal):
    """The ttys of the terminal's windows now, in one Apple event."""
    if QUIET:
        return set()
    app, what = (("iTerm2", "tty of every session of every tab of every window") if terminal.startswith("iTerm")
                 else (_safe_as_app(terminal), "tty of every tab of every window"))
    return set(re.findall(r"/dev/ttys\d+", run("osascript", "-e", f'tell application "{app}" to get {what}')[1]))


def _rc_entry():
    """Return precompiled selftest bootstrap `_rc.py` when present beside routerctl.py, else routerctl.py itself."""
    me = Path(__file__).resolve()
    boot = me.with_name("_rc.py")
    return str(boot if boot.is_file() else me)


def agy_window(run_dir, key, owner, wait=10):
    """Show the run in its worker's live agy window: the one the worker has open, else a new one.
    Returns "reused <tty>", "opened", "starting <tty>" (the window is open but its shell has not run the
    watch yet; the run's console starts in it when it does, within AGY_WINDOW_WAIT), or "failed: <why>" after a second
    try. The run folder's watch.command replays just this run."""
    me = Path(__file__).resolve()
    quiet_me = _rc_entry()
    quote = lambda s: "'" + str(s).replace("'", "'\\''") + "'"
    path, marker, why = run_dir / "watch.command", run_dir / "watch.tty", ""
    write(path, "#!/bin/zsh\n" f"cd {quote(run_dir)}\n" f"exec {quote(sys.executable)} {quote(me)} agy watch .\n")
    path.chmod(0o755)
    terminal = agy_terminal()
    state = AGY_WINS / f"{key}.json"
    with agy_win_lock(key):
        st = load(state) or {}
        live = ((pid_alive(st.get("pid")) and not st.get("closing") and agy_listed(st.get("tty", ""), terminal))
                or (not st.get("pid") and time.time() - st.get("starting", 0) < AGY_WINDOW_WAIT))  # one opening now
        if live:
            save(state, {**st, "runs": st.get("runs", []) + [str(run_dir)], "owner": owner or st.get("owner", 0)})
    meta = load(run_dir / "run.json") or {}
    task_rec = (load(AGY_TASKS / f"{meta['task']}.json") or {}) if meta.get("task") else (agy_task_for_worker(key) or {})
    init_color = task_rec.get("color", "") or worker_color(key)
    if live:  # the window's watch notes each run it is given in the run folder's watch.tty
        end = time.time() + 3 * wait
        while time.time() < end:
            if marker.exists():
                tty = read(marker).strip()
                set_tty_title(tty, agy_console_title(run_dir, key=key), terminal)
                set_tty_color(tty, init_color, terminal)
                return f"reused {tty}"
            time.sleep(min(0.3, AGY_POLL))
        st = load(state) or {}
        if not st.get("pid") and time.time() - st.get("starting", 0) < AGY_WINDOW_WAIT:  # its window is still starting
            return f"starting {st.get('window_tty') or '(the window opened for an earlier run)'}"
    wpath = AGY_WINS / f"{key}.command"
    init_title = agy_console_title(run_dir, key=key, color=init_color)
    init_tab_title = agy_tab_title(run_dir, key=key, color=init_color) if terminal.startswith("iTerm") else init_title
    color_line = worker_color_shell(init_color, terminal)
    linger = f"export ROUTER_AGY_LINGER={quote(os.environ['ROUTER_AGY_LINGER'])}\n" if os.environ.get("ROUTER_AGY_LINGER") else ""
    unseen_linger = f"export ROUTER_AGY_UNSEEN_LINGER={quote(os.environ['ROUTER_AGY_UNSEEN_LINGER'])}\n" if os.environ.get("ROUTER_AGY_UNSEEN_LINGER") else ""
    done_close = f"export ROUTER_DONE_CLOSE={quote(os.environ['ROUTER_DONE_CLOSE'])}\n" if os.environ.get("ROUTER_DONE_CLOSE") else ""
    ac_pct = f"export ROUTER_AGY_AUTO_COMPACT_PCT={quote(os.environ['ROUTER_AGY_AUTO_COMPACT_PCT'])}\n" if os.environ.get("ROUTER_AGY_AUTO_COMPACT_PCT") else ""
    title_seq = (f"printf '\\033]1;%s\\007\\033]2;%s\\007' {quote(init_tab_title)} {quote(init_title)}\n"
                 if terminal.startswith("iTerm")
                 else f"printf '\\033]1;%s\\007\\033]0;%s\\007' {quote(init_title)} {quote(init_title)}\n")
    write(wpath, f"#!/bin/zsh\n{color_line}{title_seq}{linger}{unseen_linger}{done_close}{ac_pct}"
                 f"exec {quote(sys.executable)} {quote(me)} agy watch --window {quote(key)}\n")
    wpath.chmod(0o755)
    before = terminal_ttys(terminal)
    for _ in range(2):  # a second try when the first window did not come up
        marker.unlink(missing_ok=True)
        with agy_win_lock(key):  # a new window, given this run; a watch still running for this worker exits
            save(state, {"key": key, "runs": [str(run_dir)], "owner": owner, "starting": time.time()})
        if QUIET:
            subprocess.Popen([sys.executable, quiet_me, "agy", "watch", "--window", key], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        # In the background: Terminal types the script's path into the new window's shell, so a key the operator
        # pressed elsewhere at that moment landed in front of it (2026-11-26: "a/…/watch.command", no such file).
        elif not open_background(terminal, wpath, title=init_title, color=init_color, tab_title=init_tab_title):
            why = f"open -a {terminal} failed"
            continue
        end = time.time() + wait
        tty = ""
        while time.time() < end:  # the watch writes its tty there; the window must hold that tty
            tty = read(marker).strip() if marker.exists() else ""
            if tty and agy_listed(tty, terminal):
                return "opened"
            time.sleep(AGY_POLL)
        new = sorted(terminal_ttys(terminal) - before) if not tty else []
        if new:  # the window is there, its shell is slow: wait for it, never open a second one beside it
            with agy_win_lock(key):
                st = load(state) or {}
                if not st.get("pid"):
                    save(state, {**st, "window_tty": new[0]})
            return f"starting {new[0]}"
        why = (f"the window on {tty} is not in {terminal}'s window list" if tty else
               f"the watch did not start within {wait} s and no new {terminal} window came up")
    return f"failed: {why} (tried twice)"


def cmd_agy_run(a):
    agy_exe = agy_bin()
    if not agy_exe.exists():
        sys.exit(f"agy not found at {agy_exe}")
    prompt = a.prompt if a.prompt != "-" else sys.stdin.read()
    if not prompt.strip():
        sys.exit("Give agy a prompt: the argument, or - to read it from stdin.")
    run_model = resolve_agy_model(a.model) if a.model else ""
    cont_compacted = False
    cont_compact_info = {}
    if a.conversation:
        cont_tracker = agy_conversation_compact_tracker(a.conversation, fallback_model=run_model)
        prompt, cont_compacted = cont_tracker.prepare_resume_prompt(prompt)
        if cont_compacted:
            cont_compact_info = {
                "ctx_used": cont_tracker.ctx_used, "ctx_size": cont_tracker.ctx_size,
                "ctx_pct": round(cont_tracker.ctx_pct, 1), "threshold_pct": cont_tracker.threshold_pct,
            }
    cwd = Path(a.cwd).expanduser().resolve() if a.cwd else Path.cwd()
    ensure_trusted_under_root(cwd)
    key, owner = agy_owner()
    with agy_win_lock(key):  # one agy run at a time per worker, checked and claimed under one lock
        busy = agy_running(key)
        if busy:
            meta = load(busy / "run.json") or {}
            print(f"REFUSED: {key} already has an agy run going: {busy} (task {meta.get('task') or '?'}). One agy run at "
                  "a time per worker: wait for it to end, then send a follow-up in its conversation only if its answer "
                  "is wrong or incomplete, or put all the work into one complete prompt.", file=sys.stderr)
            sys.exit(5)
        run_dir = agy_new_run_dir(prompt, key)
    events, transcript = run_dir / "events.jsonl", run_dir / "transcript.txt"
    events.touch()
    if cont_compacted:
        with open(events, "a", encoding="utf-8") as _ef:
            _ef.write(json.dumps({"event": "auto_compact", "mode": "continue_conversation",
                                  "why": "continued conversation reached context threshold",
                                  **cont_compact_info}, ensure_ascii=False) + "\n")
    alog = AgyLog(a.conversation)  # a follow-up: the conversation's earlier steps are skipped
    run_timeout = max(0.0, float(getattr(a, "timeout", 0) or 0))
    flags = []
    if (getattr(a, "dangerously_skip_permissions", False)
            or os.environ.get("ROUTER_AGY_DIRECT") == "1"
            or bool(os.environ.get("ROUTER_WORKER"))):
        flags.append("--dangerously-skip-permissions")
    for flag, val in (("--conversation", a.conversation), ("--model", run_model), ("--mode", a.mode),
                      ("--effort", a.effort)):
        if val:
            flags += [flag, val]
    cmd = [str(agy_exe), "-p", prompt, "--output-format", "stream-json"]
    if run_timeout > 0:
        cmd += ["--print-timeout", f"{int(run_timeout)}s"]
    cmd += flags
    console = not (a.no_window and QUIET)
    started_now = time.time()
    meta = {"prompt": prompt, "cwd": str(cwd), "conversation": a.conversation or "", "idle_seconds": a.idle,
            "timeout_seconds": run_timeout, "started": est(started_now), "started_ts": started_now, "console": console,
            "agy_flags": flags,
            "command": ([str(agy_exe)] + flags + ["--prompt-interactive=<prompt>"]) if console
            else cmd[:1] + ["-p", "<prompt>"] + cmd[3:]}
    task = a.task or (load(WORKERS / f"{os.environ.get('ROUTER_WORKER', '')}.json") or {}).get("task") \
        if os.environ.get("ROUTER_WORKER") or a.task else 0
    task_rec = (load(AGY_TASKS / f"{task}.json") or {}) if task else {}
    w_rec = (load(WORKERS / f"{os.environ.get('ROUTER_WORKER', '')}.json") or {}) if os.environ.get("ROUTER_WORKER") else {}
    run_title = (task_rec.get("title") or (open_tasks(w_rec).get(task) if task else "") or worker_title(w_rec)
                 or task_title(prompt))
    meta.update(worker=key, task=task or 0, title=run_title, agy_model=slug(a.model) if a.model else agy_default_model())
    save(run_dir / "run.json", meta)
    if task and str(task) in track_load():  # agy did this task's work, on this model
        track_update(task, agy=True, agy_model=meta["agy_model"])
    print(f"agy run folder: {run_dir}", file=sys.stderr, flush=True)
    if task and agy_task_stopped(task):
        write(run_dir / "stop", "stopped by operator")
        out = {"status": "ENDED", "note": "stopped by operator", "response": "", "conversation_id": a.conversation or "",
               "final_state": "", "final_report": False, "duration_seconds": 0.0, "finished": time.time(),
               "usage": {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}, "steps": [], "last_event": "",
               "window": "stopped", "console": "agy's own console (agy -i)", "run_dir": str(run_dir),
               "transcript": str(run_dir / "transcript.txt"), "events": str(run_dir / "events.jsonl"), "agy_log": ""}
        save(run_dir / "result.json", out)
        print(json.dumps(out, indent=1, ensure_ascii=False))
        sys.exit(AGY_EXIT.get("ENDED", 1))
    brains = set(os.listdir(AGY_HOME / "brain")) if (AGY_HOME / "brain").is_dir() else set()
    window = "off" if a.no_window and QUIET else agy_window(run_dir, key, owner)  # always, but in selftest
    save(run_dir / "run.json", {**meta, "window": window})
    # a task the router sent to agy never runs headless, where its run cannot stay open for the operator
    #: with no window it ends NO_CONSOLE, and the supervisor runs it once more in a new window
    direct = os.environ.get("ROUTER_AGY_DIRECT") == "1" and bool(task)
    if console and (direct or not window.startswith("failed")):
        return agy_run_console(a, run_dir, prompt, cwd, alog, brains, window)
    if console:  # no console came up: agy runs here in print mode, and a console that comes up late does not run it
        write(run_dir / "stop", "the console did not open; agy ran in print mode")
        save(run_dir / "run.json", {**meta, "window": window, "console": False})
    if window.startswith("failed"):
        replay_hint = f"open {run_dir / 'watch.command'}"
        print(f"agy window {window}; replay it with: {replay_hint}", file=sys.stderr, flush=True)
    start = last = time.time()
    proc = subprocess.Popen(cmd, cwd=str(cwd), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, env=agy_env(meta, run_dir),
                            stderr=open(run_dir / "stderr.txt", "wb"),
                            start_new_session=True)
    lines, steps, result, st = [], [], None, {}
    q = queue.Queue()

    def reader():  # agy's lines arrive on q; None when its output ends
        for line in proc.stdout:
            q.put(line)
        q.put(None)

    threading.Thread(target=reader, daemon=True).start()
    status, note, last_text, logged = "", "", "", 0.0
    with open(events, "a", encoding="utf-8") as ev_f, open(transcript, "a", encoding="utf-8") as tr_f:
        tr_f.write(f"Prompt:\n{prompt.rstrip()}\n\n")

        def handle(text):  # one line for events.jsonl, the transcript and the result
            nonlocal last_text, result
            ev_f.write(text + "\n")
            ev_f.flush()
            try:
                ev = json.loads(text)
            except ValueError:
                ev = {"event": "text", "text": text}
            if ev.get("event") != "agy_log":
                last_text = text
            if ev.get("event") == "result":
                result = ev.get("result") or {}
            alog.attach(ev.get("conversation_id") or (ev.get("step_update") or {}).get("conversation_id") or "")
            su = ev.get("step_update") or {}
            if su.get("step_type") == "tool" and su.get("state") == "DONE":
                info = su.get("tool_info") or {}
                steps.append({"tool": su.get("tool_name") or info.get("name"), "input": agy_params(info),
                              "seconds": round(su.get("duration_seconds", 0), 1),
                              "output_tail": str(info.get("output", "")).replace("\r\n", "\n")[-800:]})
            tr_f.write(ANSI_RE.sub("", agy_render(ev, st)))
            tr_f.flush()

        def pump_log(force=False):  # the steps agy's own log gained since the last look
            nonlocal last, logged
            if st.get("stream") == "text" and not force:  # not into the middle of agy's answer as it streams
                return
            logged = time.time()
            was = alog.opened
            new = alog.poll()
            if new and not was:
                handle(json.dumps({"event": "agy_log_open", "path": str(alog.path)}))
            for e in new:
                last = time.time()
                handle(json.dumps({"event": "agy_log", "entry": e}, ensure_ascii=False))

        while True:
            if time.time() - logged > 0.5:
                pump_log()
            try:
                raw = q.get(timeout=0.5)
            except queue.Empty:
                now = time.time()
                if now - last > a.idle:
                    status, note = "HUNG", f"agy wrote nothing for {int(now - last)} s (limit {int(a.idle)} s); stopped it"
                elif run_timeout > 0 and now - start > run_timeout + 30:
                    status, note = "TIMEOUT", f"agy ran past the {int(run_timeout)} s limit; stopped it"
                if status:
                    agy_stop(proc)
                    break
                continue
            if raw is None:
                break
            last = time.time()
            text = raw.decode("utf-8", errors="replace").strip()
            if re.match(r'\{\s*"event"\s*:\s*"result"', text):  # agy's log gets its last step as the result comes: show it first
                time.sleep(0.5)
                pump_log(True)
            elif '"agent_response"' in text and '"DONE"' in text and alog.path:
                try:  # a model step ended: its thinking and what each next step is for come first, from agy's log
                    idx = (json.loads(text).get("step_update") or {}).get("step_index")
                except ValueError:
                    idx = None
                wait = time.time() + 0.6
                while idx is not None and idx not in alog.seen and time.time() < wait:
                    pump_log(True)
                    if idx not in alog.seen:
                        time.sleep(0.1)
            if text:
                handle(text)
        code = proc.wait(timeout=30) if not status else proc.returncode
        time.sleep(0.5)  # agy's log gets its last steps as agy ends
        pump_log()
        if not status:
            status = (result or {}).get("status") or "NO_RESULT"
            if status == "NO_RESULT":
                note = f"agy exited with code {code} and sent no result; see stderr.txt"
        if status in ("HUNG", "TIMEOUT", "STALLED", "CRASHED", "NO_RESULT") and agy_final_done(run_dir):
            status, note = "SUCCESS", ""
        end = {"event": "runner_end", "status": status, "note": note}
        ev_f.write(json.dumps(end) + "\n")
        tr_f.write(ANSI_RE.sub("", agy_render(end, st)))
    stderr_tail = clip(read(run_dir / "stderr.txt").strip(), 1500)
    r = result or {}
    final = (load(run_dir / "final-report.json") or {}) if status == "SUCCESS" else {}
    resp = final["report"] if final.get("report") else r.get("response", "")
    out = {"status": status, "note": note, "response": resp,
           "final_state": final.get("state", ""), "final_report": bool(final.get("report")),
           "conversation_id": r.get("conversation_id") or agy_conversation(events) or a.conversation or "",
           "duration_seconds": round(time.time() - start, 1),  # this run; agy's own figures add up the conversation
           "finished": time.time(),
           "agy_duration_seconds": r.get("duration_seconds"), "num_turns": r.get("num_turns"), "usage": r.get("usage", {}),
           "steps": steps, "last_event": "" if status == "SUCCESS" else clip(last_text, 400), "agy_exit_code": proc.returncode, "stderr_tail": stderr_tail, "window": window,
           "run_dir": str(run_dir), "transcript": str(transcript), "events": str(events)}
    if out["conversation_id"]:
        out["follow_up"] = (f"{PY_CMD} {Path(__file__).resolve()} agy run --cwd {quote_arg(cwd)} "
                            f"--conversation {out['conversation_id']} \"<follow-up>\"")
    save(run_dir / "result.json", out)
    print(json.dumps(out, indent=1, ensure_ascii=False))
    sys.exit(AGY_EXIT.get(status, 1))


def agy_find_conversation(prompt, brains, since):
    """The conversation agy's console started for this prompt: a new folder in agy's brain whose log
    begins with the prompt."""
    root, want = AGY_HOME / "brain", " ".join(prompt.split())[:200]
    try:
        names = [n for n in os.listdir(root) if n not in brains]
    except OSError:
        return ""
    for n in names:
        log = root / n / ".system_generated" / "logs" / "transcript_full.jsonl"
        try:
            if log.stat().st_mtime < since - 5:
                continue
            first = json.loads(read(log).split("\n", 1)[0])
        except (OSError, ValueError):
            continue
        if want and want in " ".join(str(first.get("content", "")).split()):
            return n
    return ""


def agy_sleep_gap(now, prev, mono_now, mono_prev, threshold=None):
    """detect macOS sleep/wake or process suspension between 0.5 s poll iterations.
    On macOS, monotonic time (CLOCK_UPTIME_RAW) pauses during sleep while wall time jumps forward;
    a large wall-clock gap between ticks also signals sleep/suspension. Returns gap seconds or 0.0."""
    thresh = AGY_SLEEP_GAP if threshold is None else float(threshold)
    wall_dt = max(0.0, float(now) - float(prev))
    mono_dt = max(0.0, float(mono_now) - float(mono_prev))
    skew = wall_dt - mono_dt
    if wall_dt > thresh or skew > max(15.0, thresh / 2.0):
        return wall_dt
    return 0.0


class AgyHealthMonitor:
    """live watchdog for an agy run — tracks progress, repeated failing tool-call loops,
    and early health warnings without interrupting healthy long-running work."""

    def __init__(self, stall_repeat=None, stall_warn=None):
        self.stall_repeat = max(2, int(AGY_STALL_REPEAT if stall_repeat is None else stall_repeat))
        self.stall_warn = max(2, min(self.stall_repeat, int(AGY_STALL_WARN if stall_warn is None else stall_warn)))
        self.turns = 0
        self.tool_calls = 0
        self.consecutive_errors = 0
        self.identical_error_streak = 0
        self.last_error_sig = None
        self.last_error_tool = ""
        self.planner_error_streak = 0
        self.last_step = ""

    def reset_streaks(self):
        self.consecutive_errors = 0
        self.identical_error_streak = 0
        self.last_error_sig = None
        self.last_error_tool = ""
        self.planner_error_streak = 0

    def observe_planner(self, entry, tool_calls):
        self.turns += 1
        self.tool_calls += len(tool_calls)
        st = str(entry.get("status") or "").upper()
        if st == "ERROR":
            self.planner_error_streak += 1
        else:
            self.planner_error_streak = 0
        if tool_calls:
            c = tool_calls[-1]
            what = str((c.get("args") or {}).get("toolSummary") or c.get("name") or "step").strip().strip('"')
            self.last_step = f"running: {clip(what, 90)}"
        elif str(entry.get("content") or "").strip():
            self.last_step = f"replied: {first_sentence(entry.get('content') or '', 90)}"

    def observe_tool(self, entry, tool_name, tool_args, content):
        if str(entry.get("status") or "").upper() == "RUNNING":
            self.last_step = f"background: {clip(tool_name or 'command', 60)}"
            return
        if tool_name == "update_steps":
            return
        body = _agy_generic_body(content)
        st = str(entry.get("status") or "").upper()
        is_err = st in ("ERROR", "FAILED", "DENIED")
        if not is_err:
            if AGY_STEP_ERR_RE.search(body) or AGY_HOOK_DENIAL_RE.search(body):
                is_err = True
            else:
                m_rc = AGY_EXIT_CODE_RE.match(body) or AGY_TRUNC_EXIT_RE.search(body)
                if m_rc and int(m_rc.group(1)) != 0:
                    is_err = True
        if is_err:
            self.consecutive_errors += 1
            clean_args = {k: v for k, v in (tool_args or {}).items() if k != "toolSummary"}
            args_key = (json.dumps(clean_args, sort_keys=True, ensure_ascii=False)[:400]
                        if (tool_name or clean_args) else body[:160])
            sig = (tool_name or "step", args_key)
            if sig == self.last_error_sig:
                self.identical_error_streak += 1
            else:
                self.last_error_sig = sig
                self.identical_error_streak = 1
                self.last_error_tool = tool_name or "step"
        else:
            self.consecutive_errors = 0
            self.identical_error_streak = 0
            self.last_error_sig = None
            self.last_error_tool = ""

    def stalled_reason(self):
        if self.identical_error_streak >= self.stall_repeat:
            return (f"agy repeated the same failing tool call {self.identical_error_streak} times in a row "
                    f"({self.last_error_tool}); stopped it")
        if self.planner_error_streak >= self.stall_repeat:
            return f"agy hit {self.planner_error_streak} consecutive planner errors; stopped it"
        return ""

    def warning_text(self, idle_secs, idle_limit, active_bg=False, waiting_or_signing=False):
        if waiting_or_signing:
            return ""
        if self.identical_error_streak >= self.stall_warn:
            return f"repeated failing tool call ({self.identical_error_streak}/{self.stall_repeat}: {self.last_error_tool})"
        if self.planner_error_streak >= self.stall_warn:
            return f"consecutive planner errors ({self.planner_error_streak}/{self.stall_repeat})"
        if self.consecutive_errors >= max(4, self.stall_warn + 1):
            return f"{self.consecutive_errors} consecutive tool errors"
        if not active_bg and idle_limit > 0 and idle_secs >= max(30.0, idle_limit * 0.5):
            step = 30 if idle_limit >= 60 else max(1, int(idle_limit // 4))
            bucket = int(idle_secs // step) * step
            return f"silent for {bucket}s+ (limit {int(idle_limit)}s)"
        return ""


def agy_conv_db_stamp(cid):
    """return (max_mtime, db_size, wal_size) for agy's live conversation SQLite DB/WAL.
    While agy streams a long PLANNER_RESPONSE (before transcript_full.jsonl gets the completed step),
    agy periodically persists progress to conversations/<cid>.db(.db-wal). Idle/hung sessions never
    modify these files. Returns None when cid is empty or neither file exists."""
    cid = str(cid or "").strip()
    if not cid:
        return None
    base = AGY_HOME / "conversations"
    mt, db_sz, wal_sz, found = 0.0, -1, -1, False
    for path, is_wal in ((base / f"{cid}.db", False), (base / f"{cid}.db-wal", True)):
        try:
            st = path.stat()
            found = True
            if st.st_mtime > mt:
                mt = st.st_mtime
            if is_wal:
                wal_sz = st.st_size
            else:
                db_sz = st.st_size
        except OSError:
            pass
    return (mt, db_sz, wal_sz) if found else None


def agy_run_console(a, run_dir, prompt, cwd, alog, brains, window):
    """agy runs in the worker's agy console window, in agy's own interactive console (agy -i), where the
    operator watches every step. This side follows agy's own conversation log for the worker: each step, the turn's
    end and agy's answer, live health heartbeats, and stops agy only on a real problem (hang, crash, stuck loop, or an
    explicit --timeout cap)."""
    events, transcript = run_dir / "events.jsonl", run_dir / "transcript.txt"
    run_timeout = max(0.0, float(getattr(a, "timeout", 0) or 0))
    start = last = last_transcript_at = time.time()
    mono_prev = time.monotonic()
    sleep_resumes, sleep_seconds = 0, 0.0
    cid, status, note, response, turn_end, last_text = a.conversation or "", "", "", "", 0.0, ""
    conv_stamp = agy_conv_db_stamp(cid) if cid else None
    conv_seen = 0.0
    steps, calls, st, usage = [], [], {"log": True}, {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
    # background commands (GENERIC RUNNING) and native /swarm workers (swarm add until kill/waiting)
    # keep the run open until they finish, and agy gets AGY_SETTLE seconds after that to take its next turn.
    running, timer_conds, settle, bg_seen, final = {}, {}, 0.0, 0.0, {}
    swarm_workers, known_swarm_workers, swarm_cids = {}, set(), {}
    # keep the run open until complete. A task the router sent to agy
    # (ROUTER_AGY_DIRECT) ends only on agy's final report DONE or FAILED, or a real failure. Waiting on the operator (a
    # sign-in, a question) keeps the run and its console open; the answer goes into this same run (resume.json).
    hold = os.environ.get("ROUTER_AGY_DIRECT") == "1" and bool(getattr(a, "task", 0))
    run_meta = load(run_dir / "run.json") or {}
    key = run_meta.get("worker", "")
    compact_tracker = AgyAutoCompactTracker(
        fallback_model=str(run_meta.get("agy_model") or getattr(a, "model", "") or ""),
    )
    if _agy_is_compact_command(prompt):
        compact_tracker.mark_triggered()
    health = AgyHealthMonitor()
    health_at, last_warn, dead_since, resume_grace_until = 0.0, "", 0.0, 0.0
    child_alive, last_child_cpu = False, -1.0
    win_task_rec = (load(AGY_TASKS / f"{run_meta['task']}.json") or {}) if run_meta.get("task") else (agy_task_for_worker(key) or {})
    win_color = win_task_rec.get("color", "") or worker_color(key)
    win_title = agy_console_title(run_dir, key=key, color=win_color)
    title_tty = (read(run_dir / "watch.tty").strip() if (run_dir / "watch.tty").exists()
                 else (load(AGY_WINS / f"{key}.json") or {}).get("tty", ""))
    title_at, seen_agy_pid = 0.0, ""
    waiting, waited, nudged, prev, signing, signin_seen = {}, 0.0, False, start, False, 0.0
    # a window whose shell is slow ("starting") gets AGY_WINDOW_WAIT to start agy's console; agy's idle and
    # time limits count from when it does
    up, console_wait = False, AGY_WINDOW_WAIT if window.startswith("starting") else 60
    with open(events, "a", encoding="utf-8") as ev_f, open(transcript, "a", encoding="utf-8") as tr_f:
        tr_f.write(f"Prompt:\n{prompt.rstrip()}\n\n")

        def put(ev):
            ev_f.write(json.dumps(ev, ensure_ascii=False) + "\n")
            ev_f.flush()
            tr_f.write(ANSI_RE.sub("", agy_render(ev, st)))
            tr_f.flush()

        def write_health(now_ts, cur_pid_val, cur_status="", cur_warn=""):
            conv_active = bool(not turn_end and conv_seen > last_transcript_at and now_ts - conv_seen < min(float(a.idle), 90.0))
            h_state = ("done" if cur_status == "SUCCESS" else cur_status.lower() if cur_status
                       else "waiting" if (waiting or signing) else "starting" if not up
                       else "swarm_running" if swarm_workers
                       else "child_running" if child_alive
                       else "streaming" if conv_active else "active")
            save(run_dir / "health.json", {
                "task": int(getattr(a, "task", 0) or 0),
                "worker": key,
                "updated": now_ts,
                "state": h_state,
                "pid": cur_pid_val,
                "pid_alive": bool(cur_pid_val and pid_alive(cur_pid_val)),
                "child_alive": bool(child_alive),
                "conv_db_active": conv_active,
                "bg_tasks": len(running),
                "swarm_workers": sorted(swarm_workers),
                "last_log_at": last,
                "idle_seconds": round(max(0.0, now_ts - last), 1),
                "elapsed_seconds": round(max(0.0, now_ts - start - waited), 1),
                "turns": health.turns,
                "tool_calls": health.tool_calls,
                "consecutive_errors": health.consecutive_errors,
                "identical_error_streak": health.identical_error_streak,
                "last_step": health.last_step,
                "warning": cur_warn,
            })

        def check_conv_stream(now_ts):
            nonlocal conv_stamp, conv_seen, last
            if not (up and cid and not turn_end and not waiting and not signing):
                return False
            cur_conv = agy_conv_db_stamp(cid)
            if cur_conv is None:
                return False
            if conv_stamp is None:
                conv_stamp = cur_conv
                if cur_conv[0] > last_transcript_at + 0.01:
                    stream_cap = float(a.idle) * max(1.0, AGY_STREAM_IDLE_MULT)
                    if now_ts - last_transcript_at < stream_cap:
                        conv_seen = now_ts
                        last = max(last, min(now_ts, cur_conv[0]))
                        return True
                return False
            if cur_conv[0] > conv_stamp[0] + 0.01 or cur_conv[1:] != conv_stamp[1:]:
                conv_stamp = cur_conv
                stream_cap = float(a.idle) * max(1.0, AGY_STREAM_IDLE_MULT)
                if now_ts - last_transcript_at < stream_cap:
                    conv_seen = now_ts
                    last = now_ts
                    return True
            return False

        def resume(text, why):  # agy's console starts agy again in this conversation with text: the same run goes on
            nonlocal turn_end, last, last_transcript_at, conv_stamp, conv_seen, dead_since, resume_grace_until
            held = load(run_dir / "final-report.json") or {}
            if held and held.get("state") not in ("DONE", "FAILED"):  # its next turn end needs a new final report
                (run_dir / "final-report.json").rename(run_dir / f"held-report-{int(time.time() * 1000)}.json")
            text, did_compact = compact_tracker.prepare_resume_prompt(text)
            if did_compact:
                put({"event": "auto_compact", "mode": "compact_and_continue", "why": why,
                     "ctx_used": compact_tracker.ctx_used, "ctx_size": compact_tracker.ctx_size,
                     "ctx_pct": round(compact_tracker.ctx_pct, 1),
                     "threshold_pct": compact_tracker.threshold_pct})
            save(run_dir / "resume.json", {"conversation": cid, "prompt": text, "why": why})
            running.clear()
            timer_conds.clear()
            swarm_workers.clear()
            health.reset_streaks()
            dead_since = 0.0
            resume_grace_until = time.time() + 15.0
            turn_end, last = 0.0, time.time()
            last_transcript_at = last
            conv_stamp, conv_seen = (agy_conv_db_stamp(cid) if cid else None), 0.0
            put({"event": "resume", "why": why, "prompt": text})

        while True:
            now, mono_now = time.time(), time.monotonic()
            sleep_gap = agy_sleep_gap(now, prev, mono_now, mono_prev)
            if sleep_gap > 0.0:  # macOS sleep/wake jump resets idle window instead of false HUNG
                waited += sleep_gap
                last = last_transcript_at = now
                if bg_seen > 0.0:
                    bg_seen = now
                if conv_seen > 0.0:
                    conv_seen = now
                if turn_end > 0.0:
                    turn_end = now
                sleep_resumes += 1
                sleep_seconds += sleep_gap
                put({"event": "sleep_resume", "gap_seconds": round(sleep_gap, 1)})
            if hold and now - signin_seen > 5:  # a sign-in agy raised with `signin` is still open
                signin_seen, signing = now, agy_signin_open(key, a.task, now)
            if sleep_gap <= 0.0 and (waiting or signing):  # the operator's time does not count against agy's limits
                waited += now - prev
            prev, mono_prev = now, mono_now
            if not cid:
                cid = agy_find_conversation(prompt, brains, start)
                if cid:
                    alog.attach(cid)
                    conv_stamp = agy_conv_db_stamp(cid)
                    put({"event": "init", "conversation_id": cid, "init": {"cwd": str(cwd), "permission_mode":
                         "agy's console"}})
            new = alog.poll()
            for e in new:
                last = last_transcript_at = now
                last_text = clip(json.dumps(e, ensure_ascii=False), 400)
                compact_tracker.observe(e)
                idx, typ = e.get("step_index"), e.get("type")
                if typ == "PLANNER_RESPONSE":
                    for k in ("input_tokens", "output_tokens"):
                        usage[k] += int(e.get(k) or 0)
                    usage["total_tokens"] = usage["input_tokens"] + usage["output_tokens"]
                    tc = [c for c in e.get("tool_calls") or [] if isinstance(c, dict)]
                    calls += tc
                    health.observe_planner(e, tc)
                    turn_end = 0.0 if tc else now
                    response = str(e.get("content") or "") if not tc else response
                elif typ == "GENERIC":
                    content = str(e.get("content") or "")
                    c = _pop_log_call(calls, content)
                    c_args = (c.get("args") or {}) if isinstance(c, dict) else {}
                    c_name = c.get("name", "") if isinstance(c, dict) else ""
                    health.observe_tool(e, c_name, c_args, content)
                    if e.get("status") == "RUNNING":
                        if not c_args.get("IsDaemon"):  # daemons run indefinitely and must not hold the run open
                            m = AGY_BG_RE.search(content)
                            tid = m.group(1) if m else f"step {idx}"
                            running[tid] = now
                            if c_name == "schedule" or "Task Description: Timer:" in content:
                                timer_conds[tid] = str(c_args.get("TimerCondition") or "never")
                    else:
                        running.pop(f"step {idx}", None)
                        timer_conds.pop(f"step {idx}", None)
                        if "No background tasks are currently running" in content:
                            running.clear()
                            timer_conds.clear()
                        _agy_update_swarm_state(c_name, c_args, content, swarm_workers, known_swarm_workers, now, swarm_cids)
                    info = {"parameters": {k: v for k, v in c_args.items() if k != "toolSummary"}}
                    if c_name == "update_steps":
                        st.setdefault("labels", {})[idx] = "update_steps"
                        st.setdefault("shown_out", set()).add(idx)
                    else:
                        st.setdefault("labels", {})[idx] = f"{c_name or 'step'} {clip(agy_params(info), 120)}".strip()
                    if e.get("status") != "RUNNING":
                        steps.append({"tool": c_name, "input": agy_params(info),
                                      "output_tail": content.replace("\r\n", "\n")[-800:]})
                elif typ == "USER_INPUT":  # the prompt, or words the operator typed into agy's console
                    turn_end = 0.0
                    health.reset_streaks()
                    if waiting:  # the operator answered agy in its own console
                        agy_close_waiting(waiting, "answered in agy's console", run_dir=run_dir)
                        waiting = {}
                elif typ == "SYSTEM_MESSAGE":  # background command finished/canceled, timer fired, swarm board wakeup, or server restart
                    content = str(e.get("content") or "")
                    if "All your subagents and background tasks have been stopped" in content:
                        running.clear()
                        timer_conds.clear()
                        swarm_workers.clear()
                        settle = now
                    if AGY_SWARM_WAKE_RE.search(content):
                        turn_end = 0.0
                        settle = now
                    for tid in AGY_BG_DONE_RE.findall(content):
                        running.pop(tid, None)
                        timer_conds.pop(tid, None)
                        settle = now
                    ms = AGY_SYS_SENDER_RE.search(content)
                    if ms:
                        sender = ms.group(1)
                        if sender in timer_conds:  # one-shot timer fired
                            running.pop(sender, None)
                            timer_conds.pop(sender, None)
                            settle = now
                        for ttid, cond in list(timer_conds.items()):
                            if cond == "any" or cond == sender:  # timer canceled early by TimerCondition
                                running.pop(ttid, None)
                                timer_conds.pop(ttid, None)
                if alog.opened and len(new) and e is new[0] and not st.get("opened"):
                    st["opened"] = True
                    put({"event": "agy_log_open", "path": str(alog.path)})
                put({"event": "agy_log", "entry": e})
            if new and cid:
                conv_stamp = agy_conv_db_stamp(cid)
            # agy answered and did nothing more: a terminal DONE/FAILED final-report.json ends cleanly right away
            # (never blocked by stale timer/background IDs and never triggering AGY_NUDGE)
            if turn_end and not waiting and now - turn_end > AGY_TURN_SETTLE:
                done = load(run_dir / "final-report.json") or {}
                if done.get("state") in ("DONE", "FAILED"):
                    status = "SUCCESS"
                    break
                if hold and done.get("state") in ("NEEDS_INPUT", "BLOCKED"):
                    waiting = agy_wait_operator(a.task, key, run_dir, done, response)
                    put({"event": "waiting", "items": waiting["items"], "why": waiting["why"]})
                elif not running and not swarm_workers and (turn_end > settle or now - settle > AGY_SETTLE):
                    if not hold:
                        status = "SUCCESS"
                        break
                    more, signing = agy_take_added(a.task), agy_signin_open(key, a.task, now)  # fresh, not 5 s old
                    if more:  # work added with `agy add` while agy worked goes into this run
                        resume(more, "work the router added")
                    elif not done and not nudged and not signing:
                        nudged = True
                        resume(AGY_NUDGE, "agy ended its turn without its final report")
                    else:  # agy waits on the operator: the router asks them, and the run stays open
                        waiting = agy_wait_operator(a.task, key, run_dir, done, response)
                        put({"event": "waiting", "items": waiting["items"], "why": waiting["why"]})
            if waiting:
                more = agy_take_added(a.task)
                if more:
                    agy_close_waiting(waiting, "answered: the answer went to agy's live run", run_dir=run_dir)
                    waiting, nudged = {}, False
                    resume(more, "the operator's answer")
                elif now - waiting["since"] > AGY_WAIT_MAX:
                    status, note = "NO_ANSWER", (f"agy waited {int(AGY_WAIT_MAX // 3600)} h for the operator's answer "
                                                 f"(items {', '.join(map(str, waiting['items']))}); stopped it")
            cur_pid = read(run_dir / "agy.pid").strip() if (run_dir / "agy.pid").exists() else ""
            if cur_pid and cur_pid != seen_agy_pid:
                seen_agy_pid = cur_pid
                dead_since = 0.0
                title_tty = (read(run_dir / "watch.tty").strip() if (run_dir / "watch.tty").exists()
                             else (load(AGY_WINS / f"{key}.json") or {}).get("tty", "")) or title_tty
                set_tty_title(title_tty, win_title, agy_terminal())
                set_tty_color(title_tty, win_color, agy_terminal())
                title_at = now + 3.0  # re-apply once after agy/node startup in case OSC 0 overwrote it
            elif title_at and now >= title_at:
                title_at = 0.0
                set_tty_title(title_tty, win_title, agy_terminal())
                set_tty_color(title_tty, win_color, agy_terminal())
            # Periodic child-process liveness, CPU activity, and conversation DB streaming probe
            checked_child = False
            if up and cur_pid and (now - health_at >= AGY_HEALTH_INTERVAL or now - last > a.idle):
                child_alive, child_cpu = agy_child_activity(cur_pid)
                checked_child = True
                if child_alive:
                    bg_seen = now
                    if last_child_cpu >= 0.0 and child_cpu > last_child_cpu + 0.05:
                        last = now  # active CPU work in child command keeps run healthy
                    last_child_cpu = child_cpu
                else:
                    last_child_cpu = -1.0
                check_conv_stream(now)
            if status:
                pass
            elif (run_dir / "stop").exists():
                stop_note = read(run_dir / "stop").strip()
                status, note = "ENDED", stop_note or "stopped"
            elif agy_task_stopped(getattr(a, "task", 0)):
                status, note = "ENDED", "stopped by operator"
            elif (run_dir / "agy.exit").exists():
                if not (run_dir / "stop").exists() and agy_final_done(run_dir):
                    status, note = "SUCCESS", ""
                else:
                    status, note = "ENDED", "agy's console was closed before agy finished"
            elif not up and (run_dir / "agy.pid").exists():
                up, last, last_transcript_at, waited = True, now, now, waited + max(0.0, (now - start) - waited)
            elif not up and now - start - waited > console_wait:
                status, note = "NO_CONSOLE", f"the agy console window did not start agy within {int(console_wait)} s ({window})"
            elif not up:  # its window is still starting: agy has not begun, so no idle or time limit yet
                pass
            elif waiting or signing:  # waiting on the operator: no idle limit
                dead_since = 0.0
            else:
                done_now = agy_final_done(run_dir)
                # Fast crash detection: agy.pid vanished without agy.exit and not during resume
                if (cur_pid and now >= resume_grace_until and not (run_dir / "resume.json").exists()
                        and not pid_alive(cur_pid)):
                    dead_since = dead_since or now
                    if now - dead_since >= AGY_DEAD_GRACE:
                        if done_now:
                            status, note = "SUCCESS", ""
                        elif (run_dir / "stop").exists() or agy_task_stopped(getattr(a, "task", 0)):
                            stop_note = read(run_dir / "stop").strip() if (run_dir / "stop").exists() else ""
                            status, note = "ENDED", stop_note or "stopped by operator"
                        else:
                            status, note = "CRASHED", f"agy process (pid {cur_pid}) exited unexpectedly without completing"
                else:
                    dead_since = 0.0
                if not status:
                    stall_msg = health.stalled_reason()
                    if stall_msg:
                        if done_now:
                            status, note = "SUCCESS", ""
                        else:
                            status, note = "STALLED", stall_msg
                            put({"event": "health_alert", "kind": "STALLED", "note": stall_msg})
                if not status and done_now and now - max(last, float(done_now.get("written") or 0)) > min(30.0, float(a.idle)):
                    status, note = "SUCCESS", ""
                elif not status and conv_seen > last_transcript_at and not (child_alive or running or swarm_workers):
                    stream_cap = float(a.idle) * max(1.0, AGY_STREAM_IDLE_MULT)
                    if now - last_transcript_at >= stream_cap:
                        if done_now:
                            status, note = "SUCCESS", ""
                        else:
                            status, note = ("HUNG", f"agy wrote nothing to its log for {int(now - last_transcript_at)} s "
                                            f"(limit {int(stream_cap)} s); stopped it")
                if not status and now - last > a.idle:
                    if done_now:
                        status, note = "SUCCESS", ""
                    else:
                        check_conv_stream(now)
                        if not checked_child and cur_pid:
                            child_alive, child_cpu = agy_child_activity(cur_pid)
                            if child_alive:
                                bg_seen = now
                                if last_child_cpu >= 0.0 and child_cpu > last_child_cpu + 0.05:
                                    last = now
                                last_child_cpu = child_cpu
                            else:
                                last_child_cpu = -1.0
                        active_bg = bool(child_alive) or bool(running) or bool(swarm_workers)
                        if active_bg:
                            bg_seen = now
                        idle_limit = a.idle * (AGY_CHILD_IDLE_MULT if (child_alive or swarm_workers) else (4 if running else 1))
                        grace = (not active_bg) and bg_seen > last and now - bg_seen < min(float(a.idle), 30.0)
                        if not grace and now - last > idle_limit:
                            status, note = ("HUNG", f"agy wrote nothing to its log for {int(now - last)} s "
                                            f"(limit {int(idle_limit)} s); stopped it")
                if not status and run_timeout > 0 and now - start - waited > run_timeout:
                    if done_now:
                        status, note = "SUCCESS", ""
                    else:
                        status, note = "TIMEOUT", f"agy ran past the {int(run_timeout)} s limit; stopped it"
            cur_idle_lim = a.idle * (AGY_CHILD_IDLE_MULT if (child_alive or swarm_workers) else (4 if running else 1))
            cur_warn = ("" if status else health.warning_text(
                now - last, cur_idle_lim, active_bg=(bool(child_alive) or bool(running) or bool(swarm_workers)),
                waiting_or_signing=bool(waiting or signing),
            ))
            if cur_warn and cur_warn != last_warn:
                put({"event": "health_alert", "kind": "WARN", "note": cur_warn})
            if status or now - health_at >= AGY_HEALTH_INTERVAL or cur_warn != last_warn:
                health_at = now
                last_warn = cur_warn
                write_health(now, cur_pid, cur_status=status, cur_warn=cur_warn)
            if status:
                if status != "SUCCESS" and not (run_dir / "stop").exists():
                    write(run_dir / "stop", note)  # the console stops agy
                break
            time.sleep(AGY_POLL)
        write_health(time.time(), cur_pid, cur_status=status or "SUCCESS", cur_warn="")
        final = (load(run_dir / "final-report.json") or {}) if status == "SUCCESS" else {}
        if final.get("report"):  # agy's own final report wins over its latest turn (a later Q&A reply)
            response = final["report"]
        end = {"event": "runner_end", "status": status, "note": note}
        put({"event": "result", "result": {"status": status, "response": response, "conversation_id": cid,
                                           "final_report": bool(final.get("report")), "usage": usage}})
        put(end)
    out = {"status": status, "note": note, "response": response, "conversation_id": cid,
           "final_state": final.get("state", ""), "final_report": bool(final.get("report")),
           "duration_seconds": round(time.time() - start, 1), "finished": time.time(), "usage": usage, "steps": steps,
           "last_event": "" if status == "SUCCESS" else last_text, "window": window, "console": "agy's own console (agy -i)",
           "run_dir": str(run_dir), "transcript": str(transcript), "events": str(events), "agy_log": str(alog.path or "")}
    if sleep_resumes:
        out["sleep_resumes"] = sleep_resumes
        out["sleep_seconds"] = round(sleep_seconds, 1)
    if cid:
        out["follow_up"] = (f"{PY_CMD} {Path(__file__).resolve()} agy run --cwd {quote_arg(cwd)} "
                            f"--conversation {cid} \"<follow-up>\"")
    save(run_dir / "result.json", out)
    print(json.dumps(out, indent=1, ensure_ascii=False))
    sys.exit(AGY_EXIT.get(status, 1))


AGY_BG_RE = re.compile(r"running as a background task with task id:\s*(\S+)")
AGY_BG_LOG_RE = re.compile(r"Task logs are available at:\s*(?:file://)?([^\s\"'\n]+)")
AGY_BG_DONE_RE = re.compile(
    r'Task id "([^"]+)"\s+(?:finished|was cancel(?:ed|led)|cancel(?:ed|led)|failed|errored|stopped|terminated|timed out|completed)'
)
AGY_SWARM_WAKE_RE = re.compile(r"\[swarm\]\s+new board message|\[board\]\s+the latest message", re.I)


def _agy_update_swarm_state(tool_name, tool_args, content, swarm_workers, known_swarm_workers, now, swarm_cids=None):
    """Task 602 (from task 605): track live native /swarm workers so agy_run_console, agy_console_activity,
    and agy_inspect_silent_stall keep the run open while swarm workers are running instead of sending a
    premature AGY_NUDGE or raising a fake NEEDS_INPUT item."""
    if not isinstance(tool_args, dict):
        tool_args = {}
    body = _agy_generic_body(content)
    data = None
    if body.startswith("{"):
        try:
            obj = json.loads(body)
            if isinstance(obj, dict):
                data = obj
        except ValueError:
            data = None
    if tool_name == "swarm" or (not tool_name and isinstance(data, dict)
                                and (data.get("status") in ("added", "killed") or "members" in data)):
        action = str(tool_args.get("action") or "").lower()
        st = str((data or {}).get("status") or "").lower()
        if action == "add" or st == "added":
            names = []
            if isinstance(data, dict):
                if data.get("name"):
                    names.append((str(data["name"]), str(data.get("conversation_id") or "")))
                for list_key in ("members", "workers", "added"):
                    vals = data.get(list_key)
                    if isinstance(vals, list):
                        for item in vals:
                            if isinstance(item, dict) and item.get("name"):
                                names.append((str(item["name"]), str(item.get("conversation_id") or "")))
                            elif isinstance(item, str) and item:
                                names.append((item, ""))
            if not names:
                base = str(tool_args.get("name") or "").strip()
                tasks_arg = tool_args.get("tasks")
                try:
                    n_arg = int(tool_args.get("n") or 1)
                except (TypeError, ValueError):
                    n_arg = 1
                if base:
                    if isinstance(tasks_arg, list) and len(tasks_arg) > 0:
                        names = [(f"{base}-{i}", "") for i in range(1, len(tasks_arg) + 1)]
                    elif n_arg > 1:
                        names = [(f"{base}-{i}", "") for i in range(1, n_arg + 1)]
                    else:
                        names = [(base, "")]
            for nm, w_cid in names:
                if nm and nm != "coordinator":
                    swarm_workers[nm] = now
                    known_swarm_workers.add(nm)
                    if swarm_cids is not None and w_cid:
                        swarm_cids[nm] = w_cid
        elif action == "kill" or st == "killed":
            nm = str((data or {}).get("name") or tool_args.get("name") or "").strip()
            if nm:
                swarm_workers.pop(nm, None)
                known_swarm_workers.discard(nm)
                if swarm_cids is not None:
                    swarm_cids.pop(nm, None)
        elif action == "status" or (isinstance(data, dict) and isinstance(data.get("members"), list)):
            members = (data or {}).get("members")
            if isinstance(members, list):
                for m in members:
                    if not isinstance(m, dict):
                        continue
                    nm = str(m.get("name") or "").strip()
                    role = str(m.get("role") or "").lower()
                    if not nm or nm == "coordinator" or role == "coordinator":
                        continue
                    m_state = str(m.get("state") or "").lower()
                    killed = bool(m.get("killed")) or m_state == "killed"
                    if killed:
                        swarm_workers.pop(nm, None)
                        known_swarm_workers.discard(nm)
                        if swarm_cids is not None:
                            swarm_cids.pop(nm, None)
                    else:
                        known_swarm_workers.add(nm)
                        if swarm_cids is not None and m.get("conversation_id"):
                            swarm_cids[nm] = str(m["conversation_id"])
                        if m_state == "working":
                            swarm_workers[nm] = now
                        elif m_state in ("waiting", "stopped"):
                            swarm_workers.pop(nm, None)
    elif tool_name == "post_message":
        msg_txt = str(tool_args.get("text") or tool_args.get("message") or "")
        if msg_txt and known_swarm_workers:
            if re.search(r"(?:^|\s)@all\b", msg_txt):
                for nm in known_swarm_workers:
                    swarm_workers[nm] = now
            else:
                for nm in known_swarm_workers:
                    if re.search(rf"(?:^|\s)@{re.escape(nm)}(?=$|\s|[,.:;!?])", msg_txt):
                        swarm_workers[nm] = now


def _agy_bg_log_path(content, tid=""):
    """Extract the background task log Path from a GENERIC RUNNING entry's content (or infer from tid)."""
    from urllib.parse import unquote
    m = AGY_BG_LOG_RE.search(str(content or ""))
    if m:
        raw = unquote(m.group(1).strip().rstrip(".,);"))
        if raw:
            return Path(raw)
    if "/" in str(tid or ""):
        cid_p, task_p = str(tid).split("/", 1)
        if cid_p and task_p:
            return AGY_HOME / "brain" / cid_p / ".system_generated" / "tasks" / f"{task_p}.log"
    return None


def agy_inspect_silent_stall(run_dir, now=None, threshold=None, woke_from_sleep=False):
    """inspect a running agy run's events.jsonl AND any active background command log file
    (`.../tasks/task-*.log` referenced in events.jsonl) to detect silent stalls/deadlocks without
    false-triggering when a background command is actively writing output or when waiting on the operator."""
    now = time.time() if now is None else float(now)
    thresh = max(1.0, float(AGY_SILENT_STALL if threshold is None else threshold))
    rd = Path(run_dir)
    if not rd.is_dir() or (rd / "result.json").exists():
        return {"stalled": False, "silent_seconds": 0, "detail": "", "bg_tasks": []}
    # Never stall-alert while waiting on the operator (NEEDS_INPUT / BLOCKED / LOGIN).
    h_cur = load(rd / "health.json") or {}
    if h_cur.get("state") in ("waiting", "done", "ended"):
        return {"stalled": False, "silent_seconds": 0, "detail": "", "bg_tasks": []}
    w_info = load(rd / "waiting.json") or {}
    if w_info and any((load(item_file(i)) or {}).get("state") == "open" for i in (w_info.get("items") or [])):
        return {"stalled": False, "silent_seconds": 0, "detail": "", "bg_tasks": []}
    ev_path = rd / "events.jsonl"
    if not ev_path.is_file():
        return {"stalled": False, "silent_seconds": 0, "detail": "", "bg_tasks": []}
    try:
        ev_stat = ev_path.stat()
    except OSError:
        return {"stalled": False, "silent_seconds": 0, "detail": "", "bg_tasks": []}
    calls_q = []
    running_bg = {}
    swarm_workers, known_swarm_workers, swarm_cids = {}, set(), {}
    progress_count = 0
    conv_id = ""
    for raw_line in read(ev_path).splitlines():
        if not raw_line.strip():
            continue
        try:
            ev = json.loads(raw_line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        ev_kind = ev.get("event")
        if ev_kind == "agy_log_open":
            m_cid = re.search(r"[/\\]brain[/\\]([^/\\]+)[/\\]", str(ev.get("path") or ""))
            if m_cid:
                conv_id = m_cid.group(1)
            continue
        if ev_kind in ("init", "resume", "sleep_resume"):
            progress_count += 1
            if ev_kind == "init" and ev.get("conversation_id"):
                conv_id = str(ev.get("conversation_id") or "")
            if ev_kind == "resume":
                running_bg.clear()
                swarm_workers.clear()
                calls_q.clear()
            continue
        if ev_kind != "agy_log":
            continue
        progress_count += 1
        e = ev.get("entry") or {}
        if not isinstance(e, dict):
            continue
        idx = e.get("step_index")
        typ = e.get("type")
        if typ == "PLANNER_RESPONSE":
            tc = [c for c in (e.get("tool_calls") or []) if isinstance(c, dict)]
            calls_q.extend(tc)
        elif typ == "GENERIC":
            content = str(e.get("content") or "")
            c = _pop_log_call(calls_q, content)
            c_args = (c.get("args") or {}) if isinstance(c, dict) else {}
            c_name = c.get("name", "") if isinstance(c, dict) else ""
            if str(e.get("status") or "").upper() == "RUNNING":
                if not c_args.get("IsDaemon") and c_name != "schedule" and "Task Description: Timer:" not in content:
                    m = AGY_BG_RE.search(content)
                    tid = m.group(1) if m else f"step {idx}"
                    lp = _agy_bg_log_path(content, tid)
                    cmd_s = clip(str(c_args.get("CommandLine") or c_args.get("toolSummary") or c_name or tid), 80)
                    running_bg[tid] = {"log": lp, "cmd": cmd_s}
            else:
                running_bg.pop(f"step {idx}", None)
                if "No background tasks are currently running" in content:
                    running_bg.clear()
                _agy_update_swarm_state(c_name, c_args, content, swarm_workers, known_swarm_workers, now, swarm_cids)
        elif typ == "SYSTEM_MESSAGE":
            content = str(e.get("content") or "")
            if "All your subagents and background tasks have been stopped" in content:
                running_bg.clear()
                swarm_workers.clear()
            for tid in AGY_BG_DONE_RE.findall(content):
                running_bg.pop(tid, None)
    for sw_name in sorted(swarm_workers):
        sw_cid = swarm_cids.get(sw_name, "")
        sw_log = (AGY_HOME / "brain" / sw_cid / ".system_generated" / "logs" / "transcript_full.jsonl") if sw_cid else None
        running_bg[f"swarm:{sw_name}"] = {"log": sw_log, "cmd": f"swarm worker {sw_name}"}
    bg_snap = {}
    bg_tasks = []
    latest_mtime = ev_stat.st_mtime
    for tid, info in running_bg.items():
        lp = info.get("log")
        sz, mt = -1, 0.0
        if lp and lp.is_file():
            try:
                st_l = lp.stat()
                sz, mt = st_l.st_size, st_l.st_mtime
                if mt > latest_mtime:
                    latest_mtime = mt
            except OSError:
                pass
        short_id = tid.rsplit("/", 1)[-1]
        bg_snap[tid] = {"size": sz, "mtime": mt, "path": str(lp) if lp else ""}
        bg_tasks.append({"id": tid, "short_id": short_id, "cmd": info.get("cmd", ""), "log": str(lp) if lp else "", "size": sz, "mtime": mt})
    sw_path = rd / "stall-watch.json"
    prev = load(sw_path) or {}
    conv_stamp = agy_conv_db_stamp(conv_id) if conv_id else None
    if woke_from_sleep:
        last_progress_at = now
        last_ev_progress_at = now
    elif not prev:
        last_progress_at = min(now, latest_mtime)
        last_ev_progress_at = last_progress_at
    else:
        last_progress_at = float(prev.get("last_progress_at") or min(now, latest_mtime))
        last_ev_progress_at = float(prev.get("last_ev_progress_at") or last_progress_at)
        progressed = False
        if progress_count > int(prev.get("ev_progress_count") or 0):
            progressed = True
            last_ev_progress_at = max(now, latest_mtime)
        prev_bg = prev.get("bg_sizes") or {}
        for tid, cur in bg_snap.items():
            old = prev_bg.get(tid) or {}
            if cur["size"] >= 0 and (cur["size"] > int(old.get("size", -1)) or cur["mtime"] > float(old.get("mtime", 0.0)) + 0.01):
                progressed = True
                break
        prev_conv = prev.get("conv_stamp")
        if (not progressed and conv_stamp is not None and isinstance(prev_conv, list) and len(prev_conv) == 3
                and (conv_stamp[0] > float(prev_conv[0]) + 0.01 or (conv_stamp[1], conv_stamp[2]) != (int(prev_conv[1]), int(prev_conv[2])))):
            if now - last_ev_progress_at < thresh * max(1.0, AGY_STREAM_IDLE_MULT):
                progressed = True
        if progressed:
            last_progress_at = max(now, latest_mtime)
        elif latest_mtime > last_progress_at + 0.01 and latest_mtime <= now + 2.0 and not prev_bg and bg_snap:
            last_progress_at = latest_mtime
    # a quiet command that buffers its output (selftest --quiet writes nothing until it ends) is still working
    # when its process tree keeps burning CPU. From half the threshold on, sample the CPU time of agy's command child
    # tree; CPU growth since the last sample counts as progress. A deadlocked command burns none, so it still stalls.
    bg_cpu = None
    cpu_note = ""
    cpu_defer = False
    if bg_tasks and not woke_from_sleep and now - last_progress_at >= thresh / 2:
        bg_cpu = agy_child_cpu(read(rd / "agy.pid").strip() if (rd / "agy.pid").exists() else "")
        prev_cpu = prev.get("bg_cpu")
        if bg_cpu is not None and prev_cpu is not None and bg_cpu - float(prev_cpu) >= AGY_STALL_CPU_MIN:
            cpu_note = f"cpu +{bg_cpu - float(prev_cpu):.1f}s"
            last_progress_at = now
        elif bg_cpu is not None and prev_cpu is None:
            cpu_defer = True  # first CPU sample: judge on the next check instead of alerting blind
    save(sw_path, {
        "ev_progress_count": progress_count,
        "ev_mtime": ev_stat.st_mtime,
        "ev_size": ev_stat.st_size,
        "bg_sizes": bg_snap,
        "bg_cpu": bg_cpu,
        "conv_stamp": list(conv_stamp) if conv_stamp is not None else None,
        "last_ev_progress_at": last_ev_progress_at,
        "last_progress_at": last_progress_at,
        "last_checked_at": now,
    })
    silent_secs = max(0.0, now - last_progress_at)
    if silent_secs < thresh or cpu_defer:
        return {"stalled": False, "silent_seconds": int(silent_secs), "detail": cpu_note or ("cpu baseline" if cpu_defer else ""),
                "bg_tasks": bg_tasks}
    if bg_tasks:
        parts = []
        for b in bg_tasks[:2]:
            sz_s = f"{b['size']}B" if b["size"] >= 0 else "no log"
            lp_s = f" ({b['log']})" if b["log"] else ""
            parts.append(f"bg {b['short_id']} {sz_s}{lp_s}")
        detail = f"silent {int(silent_secs)}s (zero new events; {', '.join(parts)})"
    else:
        detail = f"silent {int(silent_secs)}s (zero new events in {ev_path})"
    return {"stalled": True, "silent_seconds": int(silent_secs), "detail": detail, "bg_tasks": bg_tasks}


def agy_check_silent_stalls(now=None, woke_from_sleep=False):
    """check every running agy task for silent stalls (zero new events + zero new bg log bytes)
    and emit a rate-limited `STALL <task> agy SILENT (<title>) <detail>` event to wake `routerctl watch`."""
    now = time.time() if now is None else float(now)
    thresh = max(1.0, float(os.environ.get("ROUTER_AGY_SILENT_STALL") or AGY_SILENT_STALL))
    rep_gap = max(1.0, float(os.environ.get("ROUTER_AGY_STALL_REPEAT_INTERVAL") or AGY_STALL_REPEAT_INTERVAL))
    emitted = []
    for t in agy_tasks():
        if t.get("state") != "running":
            continue
        runs = agy_key_runs(t.get("key", ""))
        if not runs:
            continue
        rd = runs[-1]
        if (rd / "result.json").exists():
            continue
        res = agy_inspect_silent_stall(rd, now=now, threshold=thresh, woke_from_sleep=woke_from_sleep)
        if res["stalled"]:
            with lock():
                path = AGY_TASKS / f"{t['task']}.json"
                cur = load(path) or t
                if cur.get("state") != "running":
                    continue
                prev_at = float(cur.get("last_stall_alert_at") or 0.0)
                if now - prev_at >= rep_gap:
                    cur["last_stall_alert_at"] = now
                    cur["last_stall_detail"] = res["detail"]
                    save(path, cur)
                    emit("STALL", {"id": t["task"], "worker": "agy", "kind": "SILENT"},
                         f"({cur.get('title', '')}) {res['detail']}")
                    daemon_log(f"agy {task_ref(t['task'], cur.get('title', ''))}: silent stall detected: {res['detail']}")
                    emitted.append((t["task"], res["detail"]))
        elif t.get("last_stall_detail") or t.get("last_stall_alert_at"):
            agy_task_update(t["task"], last_stall_detail="", last_stall_alert_at=0)
    return emitted
AGY_SYS_SENDER_RE = re.compile(r"\bsender=(\S+)")
AGY_SETTLE = float(os.environ.get("ROUTER_AGY_SETTLE") or 30)  # after a background command ends, agy's turn to answer
AGY_TURN_SETTLE = float(os.environ.get("ROUTER_AGY_TURN_SETTLE") or 3.0)  # pause after PLANNER_RESPONSE turn end
AGY_POLL = float(os.environ.get("ROUTER_AGY_POLL") or 0.5)  # poll interval in agy console/runner loops
AGY_WAIT_MAX = float(os.environ.get("ROUTER_AGY_WAIT") or 86400)  # how long a run waits on the operator
AGY_SIGNIN_OPEN = 1800  # a sign-in agy raised holds off agy's idle limit this long (signin_hook's SIGNIN_FRESH)
AGY_NUDGE = ("You ended your turn without your final report (agy finish). If every step is done, send it now with "
             "agy finish --state DONE, or --state FAILED if the task cannot be done. If you are waiting on the "
             "operator (a decision, a sign-in), send it with --state NEEDS_INPUT, with what you need at the top: this "
             "run stays open, and their answer comes back to you here so you carry on to the end.")


def _parse_ps_cpu_seconds(raw):
    """Parse POSIX ps `time=` strings (MM:SS.cc, HH:MM:SS, D-HH:MM:SS) into seconds."""
    s = str(raw or "").strip()
    if not s:
        return 0.0
    days = 0.0
    if "-" in s:
        d_part, s = s.split("-", 1)
        try:
            days = float(d_part)
        except ValueError:
            days = 0.0
    parts = s.split(":")
    try:
        if len(parts) == 3:
            return days * 86400.0 + float(parts[0]) * 3600.0 + float(parts[1]) * 60.0 + float(parts[2])
        if len(parts) == 2:
            return days * 86400.0 + float(parts[0]) * 60.0 + float(parts[1])
        return days * 86400.0 + float(parts[0])
    except ValueError:
        return 0.0


def agy_child_activity(pid):
    """Return (has_live_child, total_cpu_seconds) for agy.pid's active command child process tree
    (children in their own process group, distinct from MCP servers sharing agy's pgid)."""
    if not pid:
        return False, 0.0
    try:
        spid = str(int(pid))
        out = subprocess.run(["ps", "-eo", "pid=,ppid=,pgid=,time="], capture_output=True, text=True, timeout=5).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, 0.0
    pgids, ppids, cpus, direct_children = {}, {}, {}, []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4:
            p, pp, pg, tm = parts[0], parts[1], parts[2], parts[3]
            pgids[p] = pg
            ppids[p] = pp
            cpus[p] = _parse_ps_cpu_seconds(tm)
            if pp == spid:
                direct_children.append((p, pg))
    apg = pgids.get(spid)
    if not apg:
        return False, 0.0
    child_pgs = {pg for _, pg in direct_children if pg != apg}
    seed_pids = {p for p, pg in direct_children if pg != apg}
    if not seed_pids:
        return False, 0.0
    active_pids = set(seed_pids)
    for p, pg in pgids.items():
        if pg in child_pgs:
            active_pids.add(p)
    changed = True
    while changed:
        changed = False
        for p, pp in ppids.items():
            if pp in active_pids and p not in active_pids:
                active_pids.add(p)
                changed = True
    return True, round(sum(cpus.get(p, 0.0) for p in active_pids), 2)


def agy_active_child(pid):
    """True while agy.pid has a live child command in its own process group (run_command), distinct from MCP servers."""
    return agy_child_activity(pid)[0]


AGY_STALL_CPU_MIN = float(os.environ.get("ROUTER_AGY_STALL_CPU_MIN") or 0.5)  # CPU seconds between samples = working


def agy_child_cpu(pid):
    """total CPU seconds of agy's running command tree, or None when there is none or it cannot be read.
    POSIX: agy_child_activity (children in their own process group, so MCP servers are left out). Windows: every
    descendant of agy.pid except MCP servers, from Win32_Process user + kernel time."""
    if not pid:
        return None
    live, cpu = agy_child_activity(pid)
    return cpu if live else None
    try:
        spid = int(pid)
        ps = ("Get-CimInstance Win32_Process | ForEach-Object { \"$($_.ProcessId) $($_.ParentProcessId) "
              "$([int64]$_.UserModeTime + [int64]$_.KernelModeTime) $($_.CommandLine -match 'mcp')\" }")
        out = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps], capture_output=True,
                             text=True, timeout=15).stdout
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    kids, cpu, mcp = {}, {}, set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[0].isdigit() and parts[1].isdigit():
            p, pp = int(parts[0]), int(parts[1])
            kids.setdefault(pp, []).append(p)
            cpu[p] = int(parts[2]) / 1e7 if parts[2].isdigit() else 0.0
            if parts[3] == "True":
                mcp.add(p)
    seen, stack = set(), [c for c in kids.get(spid, []) if c not in mcp]
    while stack:
        p = stack.pop()
        if p in seen or p == spid:
            continue
        seen.add(p)
        stack += [c for c in kids.get(p, []) if c not in mcp]
    return round(sum(cpu.get(p, 0.0) for p in seen), 2) if seen else None


def agy_final_done(run_dir):
    """Return final-report.json dict when agy has already submitted a terminal DONE/FAILED report, else {}."""
    if not run_dir:
        return {}
    p = Path(run_dir) / "final-report.json"
    if not p.exists():
        return {}
    done = load(p) or {}
    return done if done.get("state") in ("DONE", "FAILED") and done.get("report") else {}


def agy_recover_final(out, run_dir=None):
    """if this run already wrote final-report.json with DONE/FAILED, promote it to SUCCESS so
    cmd_agy_supervise never marks a completed run FAILED or launches a second wasted retry run."""
    if out.get("status") == "SUCCESS":
        return out
    rd_val = run_dir or out.get("run_dir") or ""
    rd = Path(rd_val) if rd_val else None
    fin = agy_final_done(rd)
    if not fin:
        return out
    fixed = {**out, "status": "SUCCESS", "note": "", "response": fin["report"],
             "final_state": fin["state"], "final_report": True, "run_dir": str(rd)}
    res_path = rd / "result.json"
    existing = load(res_path) or {}
    if existing.get("status") != "SUCCESS":
        save(res_path, {**existing, "status": "SUCCESS", "note": "", "response": fin["report"],
                        "final_state": fin["state"], "final_report": True})
    return fixed


def agy_signin_open(key, task, now):
    """True while a sign-in for this agy task (raised with `signin`) is open and recent."""
    return bool(key) and any(i["kind"] == "LOGIN" and i["worker"] == key and str(i.get("task")) == str(task)
                             and now - i.get("created", now) < AGY_SIGNIN_OPEN for i in items())


def agy_take_added(task):
    """Work or an answer added to agy task <task> (`agy add`, or `close <id> --answer` on its item), taken once."""
    path = AGY_TASKS / f"{task}.add.md"
    with lock():
        text = read(path).strip() if path.exists() else ""
        if text:
            path.unlink()
    return text


def agy_wait_operator(task, key, run_dir, final, response):
    """agy waits on the operator. Its open sign-ins are what it waits on; otherwise a concise
    NEEDS_INPUT/BLOCKED item with only the operator question/choices/default goes to the router (full report stays
    in run_dir/final-report.md), which asks the operator and sends the answer back with `close <id> --answer` or
    `agy add`."""
    now = time.time()
    signins = [i["id"] for i in items() if i["kind"] == "LOGIN" and i["worker"] == key and str(i.get("task")) == str(task)]
    if signins and not final:
        why, ids = "a sign-in", signins
    else:
        state = final.get("state") or "no final report"
        raw = (final.get("report") or response or "agy stopped without saying what it needs.").strip()
        q_text, q_opts, q_def = extract_operator_question(raw, run_dir=run_dir)
        title = (load(AGY_TASKS / f"{task}.json") or {}).get("title", "")
        kind = "BLOCKED" if state == "BLOCKED" else "NEEDS_INPUT"
        item = add_item(key, kind, q_text or "agy stopped without saying what it needs.",
                        options=q_opts, default=q_def, task=task, title=title, agy_task=task, run_dir=str(run_dir))
        why, ids = f"a question ({state})", [item["id"]] + signins
    waiting = {"since": now, "items": ids, "why": why}
    save(run_dir / "waiting.json", waiting)
    return waiting


def agy_close_waiting(waiting, note, run_dir=None):
    for i in waiting.get("items", []):
        item = load(item_file(i)) or {}
        if item.get("state") == "open":
            update_item(i, state="closed", note=note)
    if run_dir:
        try:
            (Path(run_dir) / "waiting.json").unlink(missing_ok=True)
        except OSError:
            pass


def agy_send(task, text):
    """(True, message) when text was added to agy task <task> while it runs: agy gets it in its live run as soon as
    its turn ends, or at once while it waits on the operator. (False, message) when it is not running."""
    with lock():
        rec = load(AGY_TASKS / f"{task}.json") or {}
        if rec.get("state") == "running":
            with open(AGY_TASKS / f"{task}.add.md", "a", encoding="utf-8") as f:
                f.write(text + "\n\n")
    if rec.get("state") != "running":
        return False, (f"NOT_RUNNING agy {task_ref(task, rec.get('title', ''))} is not running"
                       + (f" ({rec['state']})" if rec.get("state") else "") + ", so nothing was added. Send it to agy "
                       "as a new " + (f"task in the same conversation: ./bin/routerctl agy task --continues {task} "
                                      "--title \"<what it is for>\", with all of it in one prompt."
                                      if rec.get("conversation_id") else
                                      "task naming this one: ./bin/routerctl agy task, with all of it in one prompt."))
    return True, (f"ADDED to agy {task_ref(task, rec.get('title', ''))}: agy gets it in its live run, in the same "
                  "conversation, as soon as its current turn ends, or at once if it is waiting on the operator.")


def cmd_agy_finish(a):
    """agy's final report for its run, which the runner uses as agy's answer, so a later reply to a question
    in agy's console cannot replace it. agy runs it before its last turn; ROUTER_RUN_DIR names the run folder."""
    text = read(Path(a.file).expanduser()) if a.file else (sys.stdin.read() if not sys.stdin.isatty() else "")
    if not text.strip():
        sys.exit("agy finish needs the final report: --file <path> or on stdin")
    a.task = a.task or int(os.environ.get("ROUTER_TASK") or 0)
    env_dir = os.environ.get("ROUTER_RUN_DIR", "")
    run_dir = Path(env_dir) if env_dir and (Path(env_dir) / "run.json").exists() else None
    if run_dir and str((load(run_dir / "run.json") or {}).get("task") or "") not in ("", str(a.task)):
        run_dir = None
    if not run_dir and a.task:
        runs = agy_key_runs(f"router-task{a.task}")  # indexed lookup first
        run_dir = runs[-1] if runs else None
    if not run_dir and a.task:
        for meta_path in sorted(AGY_RUNS.glob("*/run.json"), reverse=True)[:300]:
            meta = load(meta_path) or {}
            if str(meta.get("task") or "") == str(a.task) or meta.get("worker") == f"router-task{a.task}":
                run_dir = meta_path.parent
                break
    if not run_dir:
        sys.exit(f"no agy run found for task {a.task or '(none given, and no $ROUTER_TASK or $ROUTER_RUN_DIR)'}")
    md_path = run_dir / "final-report.md"
    with lock():
        if not a.file or Path(a.file).expanduser().resolve() != md_path.resolve():
            write(md_path, text.strip() + "\n")
        save(run_dir / "final-report.json", {"task": a.task, "state": a.state, "report": text.strip(),
                                             "written": time.time()})
    # print the task ID and state on their own line too, so agy never chains `echo "TASK=..."` after it.
    print(f"REPORTED agy task {a.task} ({a.state}): {md_path} ({len(text.strip())} chars saved to {run_dir / 'final-report.json'}). "
          f"End your turn now with one short confirmation line (for example: Reported {a.state} for task {a.task}.), "
          "with no tool calls and nothing still running — do not repeat the report."
          + ("" if a.state in ("DONE", "FAILED") else " Your run stays open: the router asks the operator, and their "
             "answer comes back to you in this run; then carry on to the end and send a new final report."))
    print(f"TASK={a.task} STATE={a.state}")


def agy_env(meta, run_dir):
    """agy knows its task and run folder; and its worker name, for `signin`, and pages its programs
    open go through signin_browser.py, which holds a sign-in page until `signin` has alerted the operator. in print mode too (on 2026-12-04 agy's headless run had no ROUTER_TASK, so it could not send `agy finish`)."""
    sb = Path(__file__).resolve().with_name("signin_browser.py")
    flags = meta.get("agy_flags") or []
    flag_model = ""
    for i, fl in enumerate(flags):
        if fl == "--model" and i + 1 < len(flags):
            flag_model = str(flags[i + 1] or "")
            break
    model = flag_model or str(meta.get("agy_model") or "")
    task_num = meta.get("task")
    task_started = None
    if task_num:
        t_rec = load(AGY_TASKS / f"{task_num}.json") or {}
        if t_rec.get("started"):
            task_started = t_rec["started"]
    if not task_started and meta.get("started_ts"):
        task_started = meta["started_ts"]
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
           "GIT_PAGER": "cat",
           "ROUTER_HOME": str(HOME),
           "ROUTER_PYTHON": str(Path(sys.executable).resolve()),
           "ROUTER_ROLE": "worker",
           "ROUTER_TASK": str(task_num or ""), "ROUTER_RUN_DIR": str(run_dir),
           "ROUTER_WORKER": str(meta.get("worker") or os.environ.get("ROUTER_WORKER", "")),
           "ROUTER_MODEL": model, "ROUTER_CWD": str(meta.get("cwd") or ""),
           "BROWSER": str(sb)}
    if task_started:
        try:
            env["ROUTER_TASK_STARTED"] = f"{float(task_started):.6f}"
        except (TypeError, ValueError):
            env.pop("ROUTER_TASK_STARTED", None)
    else:
        env.pop("ROUTER_TASK_STARTED", None)
    env.pop("ROUTER_SESSION_STARTED", None)
    env.pop("ROUTER_BASE_STATUSLINE", None)
    shims = Path(__file__).resolve().with_name("agy_shims")
    has_shim = (shims / "git").is_file() or (shims / "outcap").is_file()
    if has_shim:
        cur_path = env.get("PATH", "")
        parts = [p for p in (cur_path.split(os.pathsep) if cur_path else [])
                 if p and Path(p).name.lower() != "agy_shims"]
        env["PATH"] = os.pathsep.join([str(shims)] + parts)
    compact_pct = agy_worker_auto_compact_pct()
    if compact_pct > 0:
        env["AGY_CLI_AUTO_COMPACT_OVERRIDE"] = f"{compact_pct}%"
        env["ROUTER_AGY_AUTO_COMPACT_PCT"] = str(compact_pct)
    else:
        env.pop("AGY_CLI_AUTO_COMPACT_OVERRIDE", None)
        env["ROUTER_AGY_AUTO_COMPACT_PCT"] = "0"
    return env


def agy_task_kept(run_dir):
    meta = load(run_dir / "run.json") or {}
    t = meta.get("task")
    return bool(t and (load(AGY_TASKS / f"{t}.json") or {}).get("kept"))


def agy_run_transcript_path(run_dir):
    """Locate the live agy conversation transcript (transcript_full.jsonl preferred, else transcript.jsonl) for run_dir."""
    rd = Path(run_dir)
    cands = []
    res = load(rd / "result.json") or {}
    alog = str(res.get("agy_log") or "").strip()
    if alog:
        p = Path(alog)
        if p.name == "transcript.jsonl":
            cands.append(p.with_name("transcript_full.jsonl"))
        cands.append(p)
    cid = str(res.get("conversation_id") or "").strip()
    if not cid:
        meta = load(rd / "run.json") or {}
        cid = str(meta.get("conversation") or "").strip()
    if not cid and (rd / "events.jsonl").exists():
        for line in read(rd / "events.jsonl").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            if ev.get("event") == "agy_log_open" and ev.get("path"):
                p = Path(str(ev["path"]))
                if p not in cands:
                    cands.append(p)
            if not cid and ev.get("conversation_id"):
                cid = str(ev["conversation_id"]).strip()
    if cid:
        logs_dir = AGY_HOME / "brain" / cid / ".system_generated" / "logs"
        for fn in ("transcript_full.jsonl", "transcript.jsonl"):
            p = logs_dir / fn
            if p not in cands:
                cands.append(p)
    for p in cands:
        if p.is_file():
            return p
    return None


def agy_console_activity(run_dir, agy_pid=""):
    """Inspect an agy console run's live transcript to determine whether a turn/tool/background command is active
    and the latest transcript activity timestamp. Prevents auto-close (AGY_LINGER or close-idle) from killing a
    console mid-turn while the operator is chatting with the worker after DONE."""
    info = {
        "active": False,
        "has_transcript": False,
        "transcript_mtime": 0.0,
        "user_turns": 0,
        "pending_calls": 0,
        "running_steps": 0,
        "last_type": "",
    }
    log_path = agy_run_transcript_path(run_dir)
    if not log_path:
        if agy_pid and agy_active_child(agy_pid):
            info["active"] = True
        return info
    try:
        st = log_path.stat()
        info["has_transcript"] = True
        info["transcript_mtime"] = st.st_mtime
        raw = log_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return info

    turn_active = False
    last_bare_compact = False
    pending_calls = []
    running_steps = set()
    running_bg = set()
    timer_conds = {}
    swarm_workers, known_swarm_workers = {}, set()
    user_turns = 0
    last_type = ""

    for line in raw.splitlines():
        if not line.strip():
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if not isinstance(e, dict):
            continue
        idx = e.get("step_index")
        typ = str(e.get("type") or "")
        status = str(e.get("status") or "").upper()
        last_type = typ or last_type

        if typ == "USER_INPUT":
            user_turns += 1
            last_bare_compact = _agy_is_bare_compact_command(e.get("content") or "")
            turn_active = True
            pending_calls.clear()
        elif typ == "CHECKPOINT":
            if status == "RUNNING":
                turn_active = True
            elif last_bare_compact and not pending_calls and not running_steps and not running_bg:
                turn_active = False
                last_bare_compact = False
            else:
                turn_active = True
        elif typ == "PLANNER_RESPONSE":
            last_bare_compact = False
            tc = [c for c in (e.get("tool_calls") or []) if isinstance(c, dict)]
            if status == "RUNNING":
                turn_active = True
                if idx is not None:
                    running_steps.add(idx)
            else:
                running_steps.discard(idx)
                if tc and status != "ERROR":
                    pending_calls.extend(tc)
                    turn_active = True
                else:
                    pending_calls.clear()
                    turn_active = False
        elif typ == "GENERIC":
            content = str(e.get("content") or "")
            if status == "RUNNING":
                c = _pop_log_call(pending_calls, content)
                c_args = (c.get("args") or {}) if isinstance(c, dict) else {}
                c_name = c.get("name", "") if isinstance(c, dict) else ""
                m = AGY_BG_RE.search(content)
                if m:
                    # Backgrounded tool calls never receive a subsequent GENERIC DONE entry
                    # with the same step_index; completion arrives via SYSTEM_MESSAGE for tid.
                    # Never add them to running_steps, and skip daemon commands entirely.
                    if not c_args.get("IsDaemon"):
                        tid = m.group(1)
                        running_bg.add(tid)
                        if c_name == "schedule" or "Task Description: Timer:" in content:
                            timer_conds[tid] = str(c_args.get("TimerCondition") or "never")
                elif not c_args.get("IsDaemon"):
                    if idx is not None:
                        running_steps.add(idx)
                    else:
                        running_bg.add(f"step:{idx}")
                    if c_name == "schedule" or "Task Description: Timer:" in content:
                        timer_conds[f"step:{idx}"] = str(c_args.get("TimerCondition") or "never")
                turn_active = True
            else:
                if idx in running_steps:
                    running_steps.discard(idx)
                    c = None
                else:
                    c = _pop_log_call(pending_calls, content)
                c_args = (c.get("args") or {}) if isinstance(c, dict) else {}
                c_name = c.get("name", "") if isinstance(c, dict) else ""
                running_bg.discard(f"step:{idx}")
                timer_conds.pop(f"step:{idx}", None)
                if c_name == "manage_task" and str(c_args.get("Action") or "").lower() == "kill":
                    ktid = str(c_args.get("TaskId") or "").strip()
                    if ktid:
                        running_bg.discard(ktid)
                        timer_conds.pop(ktid, None)
                if "No background tasks are currently running" in content:
                    running_bg.clear()
                    timer_conds.clear()
                _agy_update_swarm_state(c_name, c_args, content, swarm_workers, known_swarm_workers, 1.0)
                # Tool finished; the model still needs to take its next PLANNER_RESPONSE turn.
                turn_active = True
        elif typ == "SYSTEM_MESSAGE":
            content = str(e.get("content") or "")
            woke = False
            if "All your subagents and background tasks have been stopped" in content:
                running_bg.clear()
                timer_conds.clear()
                swarm_workers.clear()
            if AGY_SWARM_WAKE_RE.search(content):
                woke = True
            for tid in AGY_BG_DONE_RE.findall(content):
                if tid in running_bg:
                    woke = True
                running_bg.discard(tid)
                timer_conds.pop(tid, None)
            ms = AGY_SYS_SENDER_RE.search(content)
            if ms:
                sender = ms.group(1)
                if sender in timer_conds:
                    woke = True
                    running_bg.discard(sender)
                    timer_conds.pop(sender, None)
                for ttid, cond in list(timer_conds.items()):
                    if cond == "any" or cond == sender:
                        running_bg.discard(ttid)
                        timer_conds.pop(ttid, None)
            if woke:
                turn_active = True

    active = bool(turn_active or pending_calls or running_steps or running_bg or swarm_workers or (agy_pid and agy_active_child(agy_pid)))
    info.update(
        active=active,
        user_turns=user_turns,
        pending_calls=len(pending_calls),
        running_steps=len(running_steps) + len(running_bg) + len(swarm_workers),
        last_type=last_type,
    )
    return info


AGY_WAIT_ITEM_KINDS = {"NEEDS_INPUT", "BLOCKED", "LOGIN", "PERMISSION", "FORM", "LOGIN_DIALOG"}


def agy_task_waiting(run_dir=None, key="", task=0):
    """Return True if the agy task has an open operator question/block/sign-in item or an unsettled NEEDS_INPUT/BLOCKED
    final report so auto-close never closes a tab waiting on the operator."""
    rd = Path(run_dir) if run_dir else None
    meta = (load(rd / "run.json") or {}) if rd else {}
    key = key or meta.get("worker") or ""
    task = task or meta.get("task") or 0
    try:
        for it in items(open_only=True):
            if it.get("kind") not in AGY_WAIT_ITEM_KINDS:
                continue
            if (key and it.get("worker") == key) or (task and str(it.get("task") or it.get("agy_task") or "") == str(task)):
                return True
    except OSError:
        pass
    if rd:
        final = load(rd / "final-report.json") or {}
        fstate = str(final.get("state") or "").upper()
        if fstate in ("NEEDS_INPUT", "BLOCKED"):
            trec = (load(AGY_TASKS / f"{task}.json") or {}) if task else {}
            if str(trec.get("state") or "") != "done":
                return True
    return False


def agy_task_has_followup(run_dir=None, task=0):
    """Return True when a follow-up prompt is queued for this agy run/task."""
    rd = Path(run_dir) if run_dir else None
    if rd and (rd / "resume.json").exists():
        return True
    if not task and rd:
        task = (load(rd / "run.json") or {}).get("task") or 0
    return bool(task and (AGY_TASKS / f"{task}.add.md").exists())


def _flash_sig_key(sig):
    """JSON-safe representation of an AgyTabFlasher signature (kind, token) for run_dir/flash-ack.json."""
    if not sig:
        return None
    kind, token = sig
    return json.dumps([kind, token], sort_keys=True, default=str)


def agy_flash_ack_read(run_dir, sig=None):
    """Return the acknowledgment timestamp (float) if run_dir/flash-ack.json matches sig (or any valid ack when
    sig is None), else 0.0."""
    if not run_dir:
        return 0.0
    rec = load(Path(run_dir) / "flash-ack.json") or {}
    if not isinstance(rec, dict):
        return 0.0
    acked_at = float(rec.get("acked_at") or 0.0)
    if acked_at <= 0:
        return 0.0
    if sig is not None and rec.get("sig") != _flash_sig_key(sig):
        return 0.0
    return acked_at


def agy_flash_ack_write(run_dir, sig, kind, acked_at):
    """Persist operator click/focus acknowledgment for the current flash event so auto-close waits for unseen tabs
    and starts a fresh DONE_CLOSE grace period once the operator clicks the tab."""
    if not run_dir or not sig:
        return
    try:
        save(Path(run_dir) / "flash-ack.json", {
            "sig": _flash_sig_key(sig),
            "kind": str(kind or ""),
            "acked_at": float(acked_at),
        })
    except OSError:
        pass


def agy_flash_ack_clear(run_dir):
    if not run_dir:
        return
    try:
        (Path(run_dir) / "flash-ack.json").unlink(missing_ok=True)
    except OSError:
        pass


def agy_console_linger_check(run_dir, now=None, linger=None, last_busy_at=0.0, agy_pid="", unseen_linger=None):
    """Decide whether a finished agy console is idle enough to auto-close after AGY_LINGER (default DONE_CLOSE, 120s)
    once seen/acknowledged, or AGY_UNSEEN_LINGER (default 600s) while a DONE/FAILED tab is still flashing unseen.
    Returns (can_close, updated_last_busy_at, activity):
    - Never closes if the task is kept, result.json does not exist, waiting on NEEDS_INPUT/BLOCKED/LOGIN,
      still running with a live supervisor, has a queued follow-up, or any turn/tool/bg task is active.
    - Keeps unacknowledged DONE/FAILED tabs open & flashing for AGY_UNSEEN_LINGER so the operator never misses the flash.
    - Once the operator clicks/focuses the tab (flash-ack.json), resets the idle clock to acked_at and closes after
      DONE_CLOSE so the tab never slams shut immediately on click.
    - Cancels/resets the countdown whenever the operator types or adds follow-up turns after result.json,
      and only begins a fresh countdown once all turns are completely idle."""
    now = time.time() if now is None else float(now)
    seen_grace = AGY_LINGER if linger is None else float(linger)
    if unseen_linger is not None:
        unseen_grace = max(float(unseen_linger), seen_grace)
    elif linger is not None:
        unseen_grace = seen_grace
    else:
        unseen_grace = max(AGY_UNSEEN_LINGER, seen_grace)
    rd = Path(run_dir)
    res = rd / "result.json"
    empty_act = {"active": False, "has_transcript": False, "transcript_mtime": 0.0}
    if not res.exists() or agy_task_kept(rd):
        return False, last_busy_at, empty_act
    meta = load(rd / "run.json") or {}
    task = meta.get("task") or 0
    key = meta.get("worker") or ""
    if agy_task_waiting(rd, key=key, task=task) or agy_task_has_followup(rd, task=task):
        return False, last_busy_at, empty_act
    if task:
        trec = load(AGY_TASKS / f"{task}.json") or {}
        if trec.get("state") == "running" and trec.get("pid") and pid_alive(trec["pid"]):
            return False, last_busy_at, empty_act
    try:
        res_mtime = res.stat().st_mtime
    except OSError:
        return False, last_busy_at, empty_act
    act = agy_console_activity(rd, agy_pid=agy_pid)
    if act["active"]:
        return False, max(last_busy_at, now, act["transcript_mtime"]), act
    typed_mtime = 0.0
    typed_path = rd / "typed.txt"
    if typed_path.exists():
        try:
            typed_mtime = typed_path.stat().st_mtime
        except OSError:
            typed_mtime = 0.0
    flash_kind, flash_token = agy_tab_flash_state(rd, key=key, task=task, active=False)
    acked_at = 0.0
    effective_grace = seen_grace
    if flash_kind in ("done", "failed"):
        acked_at = agy_flash_ack_read(rd, (flash_kind, flash_token))
        if acked_at <= 0:
            effective_grace = unseen_grace
    idle_since = max(res_mtime, act["transcript_mtime"], last_busy_at, typed_mtime, acked_at)
    return (now - idle_since) > effective_grace, last_busy_at, act


def agy_statusline_command():
    """Return (command_str, base_cmd) for bin/agy_statusline.py, preserving non-duplicate custom AGY_SETTINGS statusLine."""
    script = Path(__file__).resolve().with_name("agy_statusline.py")
    if not script.is_file():
        return "", ""
    base_cmd = ""
    try:
        user_sl = (load(AGY_SETTINGS) or {}).get("statusLine")
        if isinstance(user_sl, dict) and user_sl.get("enabled", True) is not False:
            cand = str(user_sl.get("command") or "").strip()
            low = cand.lower().replace("\\", "/")
            if cand and not any(skip in low for skip in ("agy_statusline.py", "agy-statusline.py", "statusline.ps1", "statusline.sh")):
                base_cmd = cand
    except Exception:
        base_cmd = ""
    return f"{quote_arg(sys.executable)} -X utf8 {quote_arg(script)}", base_cmd


def agy_console_statusline_settings(run_dir):
    """Write a per-session agy --settings JSON file wiring bin/agy_statusline.py so every worker agy console
    renders the compact Claude Code-style bottom status bar (model/effort, folder/path/branch, colored context bar,
    cumulative in/out tokens, running cost) without duplicating agy's native inline steps checklist."""
    cmd, base_cmd = agy_statusline_command()
    if not cmd:
        return "", ""
    cfg_path = Path(run_dir) / "agy-statusline-settings.json"
    save(cfg_path, {"statusLine": {"type": "command", "command": cmd}})
    return str(cfg_path), base_cmd


def agy_console(run_dir, check, more, on_title=None, flasher=None):
    """run agy's own interactive console for this run in this window, so the operator sees every step as
    agy shows it. It stays up after the run so the operator can read it, until the worker's next run (more()),
    AGY_LINGER after the run ends, a stop the runner asks for (hang, timeout), or the window must close (check()).
    Returns why it ended: "linger", "exited", "stopped", "next", or the close reason."""
    meta = load(run_dir / "run.json") or {}
    if (run_dir / "stop").exists():
        return "stopped"
    prompt, flags = read(run_dir / "prompt.txt"), list(meta.get("agy_flags", []))
    env = agy_env(meta, run_dir)
    sl_cfg, base_sl = agy_console_statusline_settings(run_dir)
    if base_sl:
        env["ROUTER_BASE_STATUSLINE"] = base_sl
    else:
        env.pop("ROUTER_BASE_STATUSLINE", None)
    old = signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C belongs to agy's console, not to this window

    def plain():
        sys.stdout.write("\x1b[?1049l\x1b[?25h\x1b[0m\n")  # agy's screen and cursor back to a plain terminal
        sys.stdout.flush()
        if sys.stdin.isatty():
            subprocess.run(["stty", "sane"], stdin=sys.stdin)

    why, proc = "exited", None
    try:
        while True:
            if flasher:
                flasher.stop()
            if on_title:
                on_title()
            sl_args = (["--settings", sl_cfg] if sl_cfg and "--settings" not in flags else [])
            args = [str(agy_bin()), *flags, *sl_args, f"--prompt-interactive={prompt}"]  # -i='…': agy's own advice
            proc = subprocess.Popen(args, cwd=meta.get("cwd") or None, env=env)
            write(run_dir / "agy.pid", str(proc.pid))
            again = {}
            last_busy_at = 0.0
            while proc.poll() is None:
                time.sleep(AGY_POLL)
                res = run_dir / "result.json"
                rpid = read(run_dir / "runner.pid").strip() if (run_dir / "runner.pid").exists() else ""
                runner_gone = bool(rpid) and not pid_alive(rpid)
                closing = check()[1]
                if closing:
                    why = closing
                elif (run_dir / "stop").exists():
                    why = "stopped"
                elif (run_dir / "resume.json").exists():  # the same run goes on with the operator's answer
                    again = load(run_dir / "resume.json") or {"prompt": "carry on"}
                    (run_dir / "resume.json").unlink(missing_ok=True)
                elif (res.exists() or runner_gone) and more():
                    why = "next"
                elif res.exists() and not agy_task_kept(run_dir):
                    can_close, last_busy_at, act = agy_console_linger_check(
                        run_dir, last_busy_at=last_busy_at, agy_pid=str(proc.pid),
                        unseen_linger=None if flasher is not None else AGY_LINGER,
                    )
                    if can_close:
                        why = "linger"
                    else:
                        if flasher:
                            flasher.tick(active=bool(act.get("active")))
                        continue
                else:
                    if flasher:
                        act_now = None
                        if res.exists():
                            act_now = bool(agy_console_activity(run_dir, agy_pid=str(proc.pid)).get("active"))
                        flasher.tick(active=act_now)
                    continue
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass
                break
            if not again:
                break
            if "--conversation" in flags:
                i = flags.index("--conversation")
                del flags[i:i + 2]
            flags = (["--conversation", again["conversation"]] if again.get("conversation") else []) + flags
            prompt = again.get("prompt") or "carry on"
            plain()
            print(f"{CYAN}agy carries on in this run ({again.get('why', 'resumed')}).{RESET}", flush=True)
    finally:
        signal.signal(signal.SIGINT, old)
        if flasher:
            flasher.stop(clear_ack=False)
        write(run_dir / "agy.exit", f"{proc.returncode if proc else ''} {why}")
        plain()
    return why


def agy_running(key):
    """The run folder of an agy run still going for this worker, or None: its runner is alive and has no result."""
    for meta_path in sorted(AGY_RUNS.glob("*/run.json"), reverse=True)[:200]:
        d = meta_path.parent
        if (not (d / "result.json").exists() and (d / "runner.pid").exists()
                and pid_alive(read(d / "runner.pid").strip()) and (load(meta_path) or {}).get("worker") == key):
            return d
    return None


def agy_new_run_dir(prompt, key):
    """A new run folder, claimed for this worker before the lock is let go: its runner.pid and run.json."""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    slug_src = re.sub(r"^/compact(?:\s+|$)", "", prompt.lstrip(), flags=re.I) or prompt
    run_dir = AGY_RUNS / f"{stamp}-{slug(' '.join(slug_src.split()[:6]))[:40]}"
    n = 2
    while run_dir.exists():
        run_dir, n = AGY_RUNS / f"{stamp}-{slug(' '.join(slug_src.split()[:6]))[:40]}-{n}", n + 1
    run_dir.mkdir(parents=True)
    write(run_dir / "prompt.txt", prompt)
    write(run_dir / "runner.pid", str(os.getpid()))
    save(run_dir / "run.json", {"worker": key})
    return run_dir


def quote_arg(p):
    s = str(p)
    return "'" + s.replace("'", "'\\''") + "'" if re.search(r"[^\w@%+=:,./-]", s) else s


def agy_conversation(events):
    for line in read(events).splitlines():
        try:
            cid = json.loads(line).get("conversation_id")
        except ValueError:
            continue
        if cid:
            return cid
    return ""


def agy_stop(proc):
    """Stop agy and anything it started: Windows Job Object / full child-tree kill, or POSIX process group."""
    job = getattr(proc, "_router_job", None)
    for sig in (signal.SIGTERM, getattr(signal, "SIGKILL", signal.SIGTERM)):
        try:
            os.killpg(proc.pid, sig)
        except (OSError, ProcessLookupError):
            return
        try:
            proc.wait(timeout=5)
            return
        except subprocess.TimeoutExpired:
            continue


def agy_show(run_dir, poll=lambda: None):
    """Print one run from its first event until it ends. poll() runs while the window waits for agy's next event.
    When writing to a live TTY, pins the latest update_steps checklist at the bottom of the terminal via DECSTBM
    so scrolling tool output never pushes it off screen."""
    events, pid_file, st, buf, done, pos = run_dir / "events.jsonl", run_dir / "runner.pid", {}, "", False, 0
    quiet_since = polled = time.time()
    meta = load(run_dir / "run.json") or {}
    panel = AgyStepPanel(task=str(meta.get("task") or ""))
    panel.install_resize_handler()
    last_plan_seq = 0

    try:
        while not done:
            panel.tick()
            if time.time() - polled > 0.3:
                poll()
                polled = time.time()
            chunk = ""
            if events.exists():
                with open(events, encoding="utf-8", errors="replace") as f:
                    f.seek(pos)
                    chunk = f.read()
                    pos = f.tell()
            if chunk:
                quiet_since = time.time()
                buf += chunk
                *whole, buf = buf.split("\n")
                for line in whole:
                    if not line.strip():
                        continue
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        ev = {"event": "text", "text": line}
                    rendered = agy_render(ev, st)
                    if rendered:
                        panel.write(rendered)
                    if st.get("plan_seq", 0) != last_plan_seq and st.get("plan"):
                        last_plan_seq = st["plan_seq"]
                        panel.update(st["plan"])
                    done = done or ev.get("event") == "runner_end"
                sys.stdout.flush()
                continue
            alive = pid_file.exists() and pid_alive(read(pid_file).strip())
            if not alive and time.time() - quiet_since > 3:
                panel.write(f"\n{YELLOW}The run ended without a final event; see {run_dir / 'stderr.txt'}{RESET}\n")
                break
            time.sleep(0.3)
    finally:
        panel.close()
    result = load(run_dir / "result.json") or {}
    if not result:
        time.sleep(1)
        result = load(run_dir / "result.json") or {}
    print(f"\n{BOLD}── agy is finished ({result.get('status', 'ended')}). ──{RESET}")
    print(f"{DIM}Full log and transcript: {run_dir}{RESET}", flush=True)


def agy_run_label(run_dir):
    """'task 42 · run 15:35:55' for a run folder."""
    meta = load(run_dir / "run.json") or {}
    started = str(meta.get("started", ""))[11:19] or run_dir.name[9:15]
    return f"{'task ' + str(meta['task']) if meta.get('task') else 'no task'} · run {started}"


def agy_task_desc(run_dir=None, key="", task=0, title=""):
    """Short plain-text description of an agy run or task (falls back to worker title or prompt snippet)."""
    meta = (load(run_dir / "run.json") or {}) if run_dir else {}
    task = task or meta.get("task") or 0
    key = key or meta.get("worker") or ""
    desc = title or meta.get("title") or ""
    if not desc and task:
        desc = (load(AGY_TASKS / f"{task}.json") or {}).get("title") or ""
    if not desc and key:
        t_rec = agy_task_for_worker(key) or {}
        desc = t_rec.get("title") or ""
        if not desc:
            w = load(WORKERS / f"{key}.json") or {}
            desc = (open_tasks(w).get(task) if task else "") or worker_title(w)
    if not desc and run_dir:
        prompt_text = meta.get("prompt") or (read(run_dir / "prompt.txt") if (run_dir / "prompt.txt").exists() else "")
        desc = task_title(prompt_text)
    return " ".join("".join(c if c.isprintable() else " " for c in str(desc)).split())


def agy_console_title(run_dir=None, key="", task=0, title="", color="", idle_until=0):
    """Terminal title bar text for an agy console window: puts color, task number, and human-readable task text
    right at the front so macOS Terminal does not truncate the description."""
    meta = (load(run_dir / "run.json") or {}) if run_dir else {}
    task = task or meta.get("task") or 0
    key = key or meta.get("worker") or ""
    task_rec = (load(AGY_TASKS / f"{task}.json") or {}) if task else (agy_task_for_worker(key) or {})
    if not task and task_rec.get("task"):
        task = task_rec["task"]
    color = color or task_rec.get("color", "") or (worker_color(key) if key else "")
    mark = f"{COLORS[color][1]} " if color in COLORS else ""
    desc = agy_task_desc(run_dir, key=key, task=task, title=title)
    if task and desc:
        base = f"{mark}task {task} · {desc}"
    elif task:
        base = f"{mark}task {task}"
    elif desc:
        base = f"{mark}{key} · {desc}" if key and key != "shell" else f"{mark}agy · {desc}"
    else:
        base = f"{mark}agy · {key}" if key else f"{mark}agy"
    if idle_until:
        suffix = f" · idle, closes {est(idle_until, '%H:%M')}"
        if len(base) > 60:
            base = base[:59].rstrip() + "…"
        return base + suffix
    return base if len(base) <= 80 else base[:79].rstrip() + "…"


def _clip_tab_desc(text, max_chars):
    """Clip a short tab description on the right so the emoji + task number prefix is never truncated."""
    text = " ".join(str(text or "").split())
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars <= 2:
        return text[:max_chars]
    cut = text[:max_chars - 1].rstrip()
    if " " in cut and len(cut.rsplit(" ", 1)[0]) >= max(6, max_chars // 2):
        cut = cut.rsplit(" ", 1)[0].rstrip(" ·-,;:/")
    return cut + "…"


def _iterm_compact_tab_title(title, max_len=ITERM_TAB_TITLE_MAX):
    """Shorten a full console title (e.g. '🟩 task 42 · add dark mode toggle to settings') into a compact
    iTerm2 tab pill title ('🟩 #636 · full lifecycle…', <= max_len) so iTerm2 never left-truncates the color emoji
    or task number."""
    s = " ".join(str(title or "").split())
    if not s:
        return s
    # Drop trailing idle suffix for tab pill compactness; full window title still carries it.
    s = re.sub(r"\s*·\s*idle,\s*closes\s+\S+\s*$", "", s)
    # Compact "task <n>" -> "#<n>" right after an optional emoji/badge prefix
    s = re.sub(r"^((?:[^\w#]\s*)*)task\s+(\d+)\b", r"\1#\2", s)
    if len(s) <= max_len:
        return s
    if " · " in s:
        head, _, desc = s.partition(" · ")
        rem = max_len - len(head) - 3
        if rem >= 4:
            return f"{head} · {_clip_tab_desc(desc, rem)}"
        return head[:max_len]
    return _clip_tab_desc(s, max_len)


def agy_tab_title(run_dir=None, key="", task=0, title="", color="", badge="", max_len=ITERM_TAB_TITLE_MAX):
    """Compact iTerm2 tab title: always keeps the color emoji, optional status badge (✅/❓), and #<task> visible at
    the front with zero left-chopping even when 3-5 tabs share the workers window."""
    meta = (load(run_dir / "run.json") or {}) if run_dir else {}
    task = task or meta.get("task") or 0
    key = key or meta.get("worker") or ""
    task_rec = (load(AGY_TASKS / f"{task}.json") or {}) if task else (agy_task_for_worker(key) or {})
    if not task and task_rec.get("task"):
        task = task_rec["task"]
    color = color or task_rec.get("color", "") or (worker_color(key) if key else "")
    mark = f"{COLORS[color][1]} " if color in COLORS else ""
    badge_part = f"{badge.strip()} " if badge and badge.strip() else ""
    desc = agy_task_desc(run_dir, key=key, task=task, title=title)
    if task:
        head = f"{mark}{badge_part}#{task}"
    elif key and key != "shell":
        head = f"{mark}{badge_part}{key}"
    else:
        head = f"{mark}{badge_part}agy"
    if not desc:
        return head[:max_len]
    rem = max_len - len(head) - 3
    if rem < 4:
        return head[:max_len]
    return f"{head} · {_clip_tab_desc(desc, rem)}"


def agy_tab_flash_state(run_dir=None, key="", task=0, active=None):
    """Return (kind, token) where kind is 'question', 'failed', 'done', or '' and token identifies the specific
    alert/completion event so focus-acknowledgment silences only the current event and re-arms automatically for any
    newer event."""
    rd = Path(run_dir) if run_dir else None
    meta = (load(rd / "run.json") or {}) if rd else {}
    key = key or meta.get("worker") or ""
    task = task or meta.get("task") or 0
    # 1. Active operator question, block, or sign-in always takes priority.
    matched_ids = []
    try:
        for it in items(open_only=True):
            if it.get("kind") not in AGY_WAIT_ITEM_KINDS:
                continue
            if (key and it.get("worker") == key) or (task and str(it.get("task") or it.get("agy_task") or "") == str(task)):
                matched_ids.append(int(it.get("id") or 0))
    except OSError:
        pass
    if matched_ids:
        return "question", ("items", tuple(sorted(matched_ids)))
    if rd:
        final = load(rd / "final-report.json") or {}
        fstate = str(final.get("state") or "").upper()
        written = float(final.get("written") or 0)
        if fstate in ("NEEDS_INPUT", "BLOCKED") and not (rd / "resume.json").exists() and active is not True:
            return "question", ("final", fstate, written)
        res_path = rd / "result.json"
        res = load(res_path) or {}
        rstatus = str(res.get("status") or "").upper() if bool(res) else ""
        if active is not True and (fstate == "FAILED" or (rstatus in ("FAILED", "ERROR", "TIMED_OUT", "INTERRUPTED") and fstate != "DONE")):
            if written > 0:
                return "failed", ("failed", written)
            try:
                res_mtime = round(res_path.stat().st_mtime, 3) if res_path.exists() else 0.0
            except OSError:
                res_mtime = 0.0
            return "failed", ("failed", 0.0, res_mtime)
        if active is not True and (fstate == "DONE" or rstatus == "SUCCESS"):
            if written > 0:
                return "done", ("done", written)
            try:
                res_mtime = round(res_path.stat().st_mtime, 3) if res_path.exists() else 0.0
            except OSError:
                res_mtime = 0.0
            return "done", ("done", 0.0, res_mtime)
    return "", None


def agy_tab_flash_kind(run_dir=None, key="", task=0, active=None):
    """Return 'question' when the task has an open operator question/block/sign-in, 'failed' when the task finished
    FAILED, 'done' when the task finished DONE (and is not currently running a follow-up turn), or '' when running normally."""
    return agy_tab_flash_state(run_dir=run_dir, key=key, task=task, active=active)[0]


class AgyTabFlasher:
    """Pulses an iTerm2 worker tab's OSC 6 tab-bar color and shows a ✅ / ❌ / ❓ title badge while a task is DONE,
    FAILED, or waiting on an operator question/sign-in, stops flashing immediately once the operator clicks/focuses
    that tab (restoring steady assigned color + clean settled title and persisting flash-ack.json), and restores
    normal styling when work resumes."""

    BADGES = {"done": "✅", "failed": "❌", "question": "❓"}

    def __init__(self, tty, color, terminal, run_dir, key="", task=0, title="", stream=None, interval=None,
                 is_focused=None):
        self.tty = tty
        self.color = color
        self.terminal = terminal or agy_terminal()
        self.run_dir = Path(run_dir) if run_dir else None
        self.key = key
        self.task = task
        self.title = title
        self.stream = stream
        self.interval = ITERM_TAB_FLASH_INTERVAL if interval is None else float(interval)
        if callable(is_focused):
            self._focus_check = is_focused
        elif self.stream is None and self.terminal.startswith("iTerm") and self.tty and str(self.tty).startswith("/dev/"):
            self._focus_check = lambda: iterm_tab_is_focused(self.tty, self.terminal)
        else:
            self._focus_check = lambda: False
        self.kind = ""
        self.sig = None
        self.acknowledged_sig = None
        self.pulse_on = False
        self.last_toggle = 0.0
        self._started_focused = False

    @property
    def flashing(self):
        return bool(self.kind) and self.acknowledged_sig != self.sig

    def _emit_seq(self, seq):
        if not seq:
            return
        if self.stream is not None:
            try:
                self.stream.write(seq)
                self.stream.flush()
            except OSError:
                pass
            return
        try:
            sys.stdout.write(seq)
            sys.stdout.flush()
            return
        except OSError:
            pass
        if not QUIET and self.tty and str(self.tty).startswith("/dev/"):
            try:
                with open(self.tty, "w", encoding="utf-8", errors="ignore") as f:
                    f.write(seq)
                    f.flush()
            except OSError:
                pass

    def _apply_badge_title(self, kind, idle_until=0):
        badge = self.BADGES.get(kind, "")
        full_title = agy_console_title(self.run_dir, key=self.key, task=self.task, title=self.title,
                                       color=self.color, idle_until=idle_until)
        if self.terminal.startswith("iTerm"):
            tab_lbl = agy_tab_title(self.run_dir, key=self.key, task=self.task, title=self.title,
                                    color=self.color, badge=badge)
            if self.stream is not None:
                self._emit_seq(f"\x1b]1;{tab_lbl}\x07\x1b]2;{full_title}\x07")
            else:
                apply_agy_title(self.tty, full_title, self.terminal, tab_title=tab_lbl)
        else:
            shown = f"{badge} {full_title}" if badge else full_title
            if self.stream is not None:
                self._emit_seq(f"\x1b]1;{shown}\x07\x1b]0;{shown}\x07")
            else:
                apply_agy_title(self.tty, shown, self.terminal)

    def _settle_steady(self, kind, now, idle_until=0):
        """Stop pulsing for the current alert/DONE/FAILED event while preserving steady assigned color and clean settled badge."""
        self.acknowledged_sig = self.sig
        self.pulse_on = False
        self._started_focused = False
        self.last_toggle = now
        agy_flash_ack_write(self.run_dir, self.sig, kind, now)
        if self.terminal.startswith("iTerm"):
            self._emit_seq(iterm_tab_color_seq(self.color))
        self._apply_badge_title(kind, idle_until=idle_until)

    def tick(self, now=None, active=None, idle_until=0):
        now = time.time() if now is None else float(now)
        kind, token = agy_tab_flash_state(self.run_dir, key=self.key, task=self.task, active=active)
        sig = (kind, token) if kind else None
        if not kind:
            if self.kind or self.pulse_on or self.acknowledged_sig is not None:
                self.kind = ""
                self.sig = None
                self.acknowledged_sig = None
                self.pulse_on = False
                self._started_focused = False
                self.last_toggle = now
                agy_flash_ack_clear(self.run_dir)
                self._apply_badge_title("", idle_until=idle_until)
                if self.terminal.startswith("iTerm"):
                    self._emit_seq(iterm_tab_color_seq(self.color))
            return ""
        if sig != self.sig:
            self.kind = kind
            self.sig = sig
            self.last_toggle = now
            if agy_flash_ack_read(self.run_dir, sig) > 0:
                self.acknowledged_sig = sig
                self.pulse_on = False
                self._started_focused = False
                self._apply_badge_title(kind, idle_until=idle_until)
                if self.terminal.startswith("iTerm"):
                    self._emit_seq(iterm_tab_color_seq(self.color))
                return kind
            agy_flash_ack_clear(self.run_dir)
            self.acknowledged_sig = None
            self.pulse_on = True
            self._started_focused = bool(self._focus_check())
            self._apply_badge_title(kind, idle_until=idle_until)
            if self.terminal.startswith("iTerm"):
                self._emit_seq(iterm_tab_flash_seq(kind, self.color, pulse_on=True))
            return kind
        if self.acknowledged_sig == sig:
            return kind
        focused = bool(self._focus_check())
        if focused:
            if (not self._started_focused) or (now - self.last_toggle) >= self.interval:
                self._settle_steady(kind, now, idle_until=idle_until)
            return kind
        if self._started_focused:
            self._started_focused = False
        if self.terminal.startswith("iTerm") and (now - self.last_toggle) >= self.interval:
            self.pulse_on = not self.pulse_on
            self.last_toggle = now
            self._emit_seq(iterm_tab_flash_seq(kind, self.color, pulse_on=self.pulse_on))
        return kind

    def stop(self, idle_until=0, clear_ack=True):
        if not self.kind and not self.pulse_on and self.acknowledged_sig is None:
            if clear_ack:
                agy_flash_ack_clear(self.run_dir)
            return
        self.kind = ""
        self.sig = None
        self.acknowledged_sig = None
        self.pulse_on = False
        self._started_focused = False
        self.last_toggle = 0.0
        if clear_ack:
            agy_flash_ack_clear(self.run_dir)
        self._apply_badge_title("", idle_until=idle_until)
        if self.terminal.startswith("iTerm"):
            self._emit_seq(iterm_tab_color_seq(self.color))


def apply_agy_title(tty, title, terminal="", tab_title=""):
    """Write the agy console window/tab title via OSC 1/2 (iTerm2) or OSC 1/0 (Terminal) and AppleScript."""
    term = terminal or agy_terminal()
    if term.startswith("iTerm"):
        shown_tab = tab_title or _iterm_compact_tab_title(title)
        sys.stdout.write(f"\x1b]1;{shown_tab}\x07\x1b]2;{title}\x07")
        sys.stdout.flush()
        if tty:
            set_tty_title(tty, title, term, tab_title=shown_tab)
        return
    sys.stdout.write(f"\x1b]1;{title}\x07\x1b]0;{title}\x07")
    sys.stdout.flush()
    if tty:
        set_tty_title(tty, title, term)


def agy_typed(run_dir, line):
    """A line typed into the window: noted in the run folder's typed.txt and ignored, so words the operator meant for
    another window (this one can take the keys while it is Terminal's front window) never close it."""
    with open(run_dir / "typed.txt", "a", encoding="utf-8") as f:
        f.write(f"{est(time.time(), '%H:%M:%S %Z')}: {len(line.strip())} characters typed here, ignored\n")
    print(f"{DIM}Ignored: this window only shows agy's log.{RESET}", flush=True)


def agy_close_later(tty):
    """Close this window once its watch has exited. Terminal keeps a window whose shell has exited open, showing
    [Process completed], unless its profile says otherwise, and this Mac's profile does not: that is why
    finished agy windows stayed open."""
    if QUIET or not tty.startswith("/dev/"):
        return
    subprocess.Popen([sys.executable, _rc_entry(), "agy", "close-window", tty, "--after",
                      str(os.getpid())], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def cmd_agy_close_window(a):
    terminal = agy_terminal()
    end = time.time() + 30
    while time.time() < end and pid_alive(a.after):
        time.sleep(0.2)
    while time.time() < end and window_open(a.tty, terminal):
        close_window(a.tty, terminal)  # only once nothing runs in it: a tty is reused by later windows
        time.sleep(0.5)
    if terminal.startswith("iTerm"):
        iterm_prune_stale_worker_window()


def cmd_agy_watch(a):
    """A worker's live agy window (--window <worker>), or the replay of one run (a run folder)."""
    if a.window:
        return agy_watch_window(a.window)
    run_dir = Path(a.run_dir).resolve()
    tty = os.ttyname(sys.stdin.fileno()) if sys.stdin.isatty() else ""
    replay_title = f"agy replay · {agy_console_title(run_dir)}"
    apply_agy_title(tty, replay_title)
    print(f"{BOLD}{replay_title}  ({agy_run_label(run_dir)}){RESET}  {DIM}{run_dir}{RESET}")
    if (run_dir / "prompt.txt").exists():
        print(f"{BOLD}Prompt:{RESET} {read(run_dir / 'prompt.txt').rstrip()}\n")
    agy_show(run_dir)
    if tty:  # the window closes when this exits, so wait for the operator to read it
        import select
        print(f"Press Return to close this window. It closes by itself in {AGY_HOLD // 60} minutes.", flush=True)
        end = time.time() + AGY_HOLD
        while time.time() < end and select.select([sys.stdin], [], [], max(0, end - time.time()))[0]:
            line = sys.stdin.readline()
            if not line.strip():
                break
            agy_typed(run_dir, line)
        agy_close_later(tty)


def agy_watch_window(key):
    """One window per worker: shows each agy run the worker starts, in order, with the task and run it is
    on in its title and a header. AGY_LINGER after the last run ends with no new one, or when the worker's claude
    session ends, or on Return on an empty line while no run is showing, it closes itself."""
    import select
    me_path = Path(__file__).resolve()
    code_mtime = me_path.stat().st_mtime_ns
    state, me = AGY_WINS / f"{key}.json", os.getpid()
    tty = os.ttyname(sys.stdin.fileno()) if sys.stdin.isatty() else ""
    with agy_win_lock(key):
        st = load(state) or {}
        reload_pid = int(os.environ.pop("ROUTER_AGY_RELOAD_PID", "0") or 0)
        reloaded = st.get("pid") in (me, reload_pid) and bool(st.get("pid")) and isinstance(st.get("shown"), int)
        shown = st["shown"] if reloaded else 0
        noted = set(st.get("runs", [])[:shown]) if reloaded else set()
        last_run = Path(st["runs"][shown - 1]) if reloaded and 0 < shown <= len(st.get("runs", [])) else None
        st.update(pid=me, tty=tty, shown=shown)
        st.pop("starting", None)
        save(state, st)

    def check():  # (runs, why this window must close or ""), and each run it was given is noted in its folder
        st = load(state) or {}
        runs = st.get("runs", [])
        for r in runs:
            if r not in noted:
                noted.add(r)
                write(Path(r) / "watch.tty", tty or "no-tty")
                if shown and runs.index(r) >= shown:
                    next_title = agy_console_title(Path(r), key=key)
                    print(f"\n{CYAN}Next in this window: {next_title} ({agy_run_label(Path(r))}) — starts when this one ends.{RESET}",
                          flush=True)
        if st.get("pid") != me:
            return runs, "a new agy window took over for this worker"
        if st.get("closing"):
            return runs, str(st.get("closing_reason") or "closed by operator")
        if st.get("owner") and not pid_alive(st["owner"]):
            return runs, "the worker's session ended"
        return runs, ""

    def typing():  # drain what was typed: a line is ignored; True on Return on an empty line
        while tty and select.select([sys.stdin], [], [], 0)[0]:
            line = sys.stdin.readline()
            if not line or not line.strip():
                return bool(line)
            agy_typed(last_run or AGY_RUNS, line)
        return False

    class Close(Exception):
        pass

    def poll():
        why = check()[1]
        if why:
            raise Close(why)
        typing()

    why = ""
    try:
        while True:
            runs, why = check()
            if why:
                break
            if shown < len(runs):
                try:
                    if me_path.stat().st_mtime_ns != code_mtime:  # reload upgraded routerctl.py before next run
                        with agy_win_lock(key):
                            st_cur = load(state) or {}
                            if st_cur.get("pid") == me:
                                save(state, {**st_cur, "shown": shown})
                        sys.stdout.flush()
                        sys.stderr.flush()
                        os.execv(sys.executable, [sys.executable, str(me_path), "agy", "watch", "--window", key])
                except OSError:
                    pass
                last_run = Path(runs[shown])
                shown += 1
                label = agy_run_label(last_run)
                meta = load(last_run / "run.json") or {}
                task_rec = (load(AGY_TASKS / f"{meta['task']}.json") or {}) if meta.get("task") else {}
                color = task_rec.get("color", "") or worker_color(key)
                terminal = agy_terminal()
                win_title = agy_console_title(last_run, key=key, color=color)
                apply_worker_color(color, terminal)
                apply_agy_title(tty, win_title, terminal)
                print(f"\n{BOLD}{'━' * 70}\n{win_title}  ({label}){RESET}"
                      f"{'  (run ' + str(shown) + ' in this window)' if shown > 1 else ''}")
                print(f"{DIM}{last_run}{RESET}")
                if meta.get("conversation"):
                    print(f"{DIM}Follow-up in agy conversation {meta['conversation']}{RESET}")
                if meta.get("console"):  # agy's own console runs the task here
                    print(f"{DIM}agy's own console starts now; you can scroll it and type to agy in it.{RESET}",
                          flush=True)
                    tab_lbl = agy_tab_title(last_run, key=key, color=color) if terminal.startswith("iTerm") else win_title
                    flasher = AgyTabFlasher(tty, color, terminal, last_run, key=key, task=meta.get("task") or 0)
                    def _reapply_style(t=win_title, tt=tab_lbl, c=color, term=terminal):
                        apply_worker_color(c, term)
                        apply_agy_title(tty, t, term, tab_title=tt)
                    ended = agy_console(last_run, check, lambda: len(check()[0]) > shown,
                                        on_title=_reapply_style, flasher=flasher)
                    apply_worker_color(color, terminal)
                    if ended == "linger":
                        raise Close(f"no new agy run in {_linger_words(AGY_LINGER)}")
                    if ended not in ("exited", "stopped", "next"):
                        raise Close(ended)
                    print(f"{DIM}agy's console for {win_title} ({label}) ended ({ended}).{RESET}", flush=True)
                    continue
                if (last_run / "prompt.txt").exists():
                    print(f"{BOLD}Prompt:{RESET} {read(last_run / 'prompt.txt').rstrip()}\n", flush=True)
                agy_show(last_run, poll)
                continue
            idle_meta = (load(last_run / "run.json") or {}) if last_run else {}
            idle_task = idle_meta.get("task") or 0
            idle_task_rec = (load(AGY_TASKS / f"{idle_task}.json") or {}) if idle_task else (agy_task_for_worker(key) or {})
            idle_color = idle_task_rec.get("color", "") or worker_color(key)
            idle_term = agy_terminal()
            apply_worker_color(idle_color, idle_term)
            idle_flasher = AgyTabFlasher(tty, idle_color, idle_term, last_run, key=key, task=idle_task) if last_run else None
            idle_fkind, idle_ftok = agy_tab_flash_state(last_run, key=key, task=idle_task, active=False) if last_run else ("", None)
            idle_unseen = bool(idle_fkind in ("done", "failed") and agy_flash_ack_read(last_run, (idle_fkind, idle_ftok)) <= 0)
            idle_grace = AGY_UNSEEN_LINGER if idle_unseen else AGY_LINGER
            closes = time.time() + idle_grace
            idle_title = agy_console_title(last_run, key=key, color=idle_color, idle_until=closes)
            apply_agy_title(tty, idle_title, idle_term)
            if idle_flasher:
                idle_flasher.tick(active=False, idle_until=closes)
            idle_was_flashing = bool(idle_flasher and idle_flasher.flashing)
            idle_who = agy_console_title(last_run, key=key) if last_run else key
            print(f"Waiting for {idle_who}'s next agy run. This window closes by itself at {est(closes, '%H:%M %Z')} if none "
                  "comes, or now on Return on an empty line.", flush=True)
            while not why and len(runs) == shown:
                if idle_flasher:
                    idle_flasher.tick(active=False, idle_until=closes)
                    if idle_was_flashing and not idle_flasher.flashing and idle_flasher.acknowledged_sig is not None:
                        closes = time.time() + AGY_LINGER
                        idle_grace = AGY_LINGER
                        idle_was_flashing = False
                    elif idle_flasher.flashing:
                        idle_was_flashing = True
                idle_waiting = bool(last_run and agy_task_waiting(last_run, key=key, task=idle_task))
                if time.time() > closes and not (last_run and agy_task_kept(last_run)) and not idle_waiting:
                    why = f"no new agy run in {_linger_words(idle_grace)}"
                elif tty and select.select([sys.stdin], [], [], 0.5)[0]:
                    if typing():
                        why = "Return pressed"
                    else:
                        closes = time.time() + AGY_LINGER
                else:
                    time.sleep(AGY_POLL if not tty else 0)
                runs, gone = check()
                why = gone or why
                with agy_win_lock(key):  # a run given to this window after the check is shown, not dropped
                    st = load(state) or {}
                    if why and st.get("pid") == me and len(st.get("runs", [])) > shown and "session" not in why:
                        why, runs = "", st["runs"]
                    elif why and st.get("pid") == me:
                        save(state, {**st, "closing": True})
            if idle_flasher:
                idle_flasher.stop()
            if why:
                break
    except Close as exc:
        why = str(exc)
    except KeyboardInterrupt:
        why = "interrupted"
    with agy_win_lock(key):  # the next run from this worker opens a new window
        st = load(state) or {}
        if st.get("pid") == me:
            save(state, {**st, "closing": True})
    print(f"{DIM}Closing this window: {why}.{RESET}", flush=True)
    agy_close_later(tty)


def cmd_agy_result(a):
    """Print a run's result again: the newest run by default, or the run folder given."""
    run_dir = Path(a.run_dir).resolve() if a.run_dir else max(AGY_RUNS.glob("*/result.json"), default=Path(),
                                                              key=lambda p: p.stat().st_mtime).parent
    r = load(run_dir / "result.json")
    if not r:
        sys.exit(f"No result in {run_dir} yet.")
    print(json.dumps(r, indent=1, ensure_ascii=False))


# the router sends a task to agy itself, with no Claude worker window in between. `agy task` records the task (its number, title and track record) and starts a supervisor in the
# background. The supervisor runs `agy run` (agy's own console in a window, task 488), runs it once more if it hangs or
# gives no result, sends work added meanwhile (`agy add`) as a follow-up in the same conversation, then records the
# result, puts it in the Results tab and raises an AGY event, which the router's watch prints. `agy report` gives the
# router the result to tell the operator: agy's own answer, which no Claude worker checked.
AGY_TASKS = STATE / "agy-tasks"
AGY_PARALLEL = ("Run independent queries and API calls at the same time (one script that runs them in parallel, or "
                "background commands), never one after another.")  # agy rule 6, on every prompt
# Standing execution guidelines injected when global agy rules are missing, stale, or over budget.
AGY_FAST = ("When a sign-in status check says a sign-in is expired, never pass over it in silence, and never take a worse "
            "or slower route only because of it. If another source does the job as well and as fast, use it and name it "
            "in your answer. Otherwise present the sign-in yourself and carry on: first run "
            f"{PY_CMD} {HOME / 'bin' / 'routerctl.py'} signin --site \"<service or site>\" --account \"<account to use>\" --why "
            "\"<what it is needed for>\" (add --url <sign-in URL>, --browser <Browser>, or --code <code> when applicable); "
            "it alerts the operator with what the sign-in is for before anything opens, and nothing may open a sign-in before it. "
            "Then start the sign-in (with --url, the page it opens links to the URL: do not open it yourself), keep doing the "
            "other steps, wait for the sign-in to finish (check it about every minute), and carry on. A sign-in never ends your "
            "task: your run stays open while you wait.",
            "Authenticated browser portal tabs: whenever a tab still on the portal domain shows a stale-tab modal ('You need to "
            "sign in again', 'Session expired') or an empty/unloaded view, reload the tab once (location.reload()) and wait 5-8 "
            "seconds for silent session/SSO refresh BEFORE ever calling routerctl signin or raising a LOGIN / NEEDS_INPUT item. "
            "Only alert the operator with routerctl signin if, after reloading, the tab actually redirects to an identity "
            "sign-in page or still blocks interaction with an active credential/MFA prompt.",
            "When every source shows nothing open or nothing found, report at once; do not audit closed history.",
            "Keep each command's total combined stdout under ~4 KB (agy truncates at ~10 KB; even 1 truncation is flagged): "
            "pipe ad-hoc or multi-section commands through `| outcap` (worker PATH shim capping at 6 KB with zero BrokenPipeError "
            "and saving overflow to `$ROUTER_RUN_DIR/oc-*.txt` as `Full: <path> (read_file)` — inspect with `read_file` up to "
            "46 KB instead of re-running serial re-slice scripts), filter lists in code before printing counts + <=10 compact rows, "
            "exclude `.git`/`.worktrees`/`.claude/worktrees`/`agy-runs`/`node_modules`/`__pycache__` in every tree walk, "
            "pass `--no-progress` or `-q` to `git fetch`/`pull`/`push`/`clone`, pass `--quiet` to `routerctl selftest`, and "
            "use parallel `read_file(StartLine, EndLine)` calls instead of dumping file contents via `run_command`.",
            "Never repeat the same read-only command, script, or query (including py_compile, doctor, selftest, git status, "
            "or API list checks) without an intervening edit or state change (1 pre-write read + 1 post-write read-back is complete). "
            "Iterate with targeted `selftest --part <affected> --quiet` + `py_compile` + `doctor`.",
            "Never build binary deliverables (such as .docx files) unless explicitly requested. Render multi-KB (>2 KB) "
            "audit/review Markdown files in Python from saved query JSON rather than hand-writing via `write_file`.",
            "For remote Python over ssh, pipe a local single-quoted heredoc (ssh host 'python3 -' << 'PY'), avoid "
            "backslashes inside f-string {...} (Python <3.12 SyntaxError), and guard glob opens with os.path.isfile().",
            "Read-only lookups target 2-4 turns (1-2 query turns): combine saved auth reuse, entity resolution, and all "
            "authoritative filtered queries in parallel in ONE script on turn 1, then report immediately once answered. "
            "For browser MCP lookups, batch schema reads on turn 1, open SPA portals with `background: false` so grids hydrate, "
            "chain async polling and UI inspection into ONE async `run_script`, and close extra tabs before the finish turn.",
            "Right-size scripts and scope: query only what answers the question accurately and keep ad-hoc scripts single-pass.",
            "Never call manage_task status to poll any background command: use WaitMsBeforeAsync: 10000, do independent work, "
            "then end your turn with no tool calls so reactive wakeup delivers completion.",
            "On an early exit, do not spend a turn only to mark steps skipped; keep the active step in_progress while any "
            "check, query, verification, edit, build, or cleanup call is running and only mark all steps done/skipped in "
            "the final turn alongside strictly the fast final-report.md write + agy finish.")
AGY_EXPEDIENT = ("Pick the best and most expedient way of accomplishing the task. A method named in this prompt is "
                 "information you can use, not a fixed order, except the rules on sign-ins and sensitive data handling.")
AGY_WHOLE = ("Do every step of this task yourself, from start to end, including closing out, writing up, reading back, "
             "and verifying. Never hand a step off to another agent or worker.")
AGY_LEARN = ("When you meet a step you do not know how to do, learn how and do it: read the project's docs and skills, "
             "the vendor's documentation, and try the tool. When you learn a new working method, write it down where "
             "you will find it next time (the skill you used, or a learned-<topic>.md rule in ~/.gemini/config/rules/) "
             "and say where in your answer.")
AGY_HOLD = ("Hold only what the operator must decide (an important finding that needs their judgment): finish every "
            "other step you can, then send your report with agy finish --state NEEDS_INPUT. Keep ## Waiting on the "
            "operator to a concise 3-6 line block (1 plain sentence asking the decision, short choices on separate "
            "lines with (default) marked, and 1 short line on what happens next; put details in the sections below), "
            "and end your turn. Your run stays open: the router asks the operator, their answer comes back to you in "
            "this same run, and you carry on to the end. Never quit before every step is done.")
# Answer operator questions immediately and always end with one final report via agy finish.
AGY_ANSWER = ("When the operator asks you something while you work (typed in your console, or added to your task), "
              "answer it at once in plain words in your very next message, before other work; if the task is not "
              "done, keep working in that same turn.")
AGY_REPORT = (f"End every task with one final report: write it to $ROUTER_RUN_DIR/final-report.md, run {PY_CMD} "
              f"{HOME / 'bin' / 'routerctl.py'} agy finish $ROUTER_TASK --state DONE|NEEDS_INPUT|BLOCKED|FAILED "
              "--file $ROUTER_RUN_DIR/final-report.md (it prints TASK=<n> STATE=<state> itself: never chain an echo after it), "
              "then end your turn with ONE short confirmation line (e.g. "
              "`Reported DONE for task $ROUTER_TASK.`), with no tool calls — do not repeat the full report in chat "
              "(the router reads final-report.json directly). Format DONE/FAILED final-report.md in plain English: "
              "`You asked:` line -> `🟢🟢 **one-sentence verdict.** 🟢🟢` -> 3-5 short flat bullets with bold "
              "plain-English lead-ins -> brief closing line (no ### sub-headings, no tables, no unasked jargon/code "
              "paths); for NEEDS_INPUT/BLOCKED put the concise `## Waiting on the operator` block at the very top "
              "above `---`. DONE only when every step is done; FAILED only when the task cannot be done; NEEDS_INPUT "
              "or BLOCKED keeps your run open for the operator's answer. While a background command is still running and you "
              "have no other work, end your turn with no tool calls to wait for reactive wakeup (do not poll manage_task status "
              "and do not call agy finish yet); never call agy finish while a background command or subagent is still running, "
              "and never end a task on a short reply to a question without calling agy finish.")
# Display live update_steps progress in every worker console on every task.
# Live update_steps checklist on every task, always in parallel (zero extra turns), kept in_progress during all active work.
AGY_PROGRESS = (
    "Display live task progress with update_steps on EVERY task (including short 1-3 step lookups and quick fixes) "
    "without adding extra turns: call update_steps on turn 1 in parallel with your first tool call(s) (short "
    "plain-English steps, first step in_progress), update it in parallel whenever moving to the next step "
    "(marking completed steps done and the next in_progress), and keep the active step marked in_progress whenever "
    "ANY check, query, verification, edit, test, build, or MCP/cleanup call (such as close_page/close_tabs or "
    "non-report write_file) is running — NEVER mark all steps done/skipped in "
    "the same turn as a network, verification, build, MCP cleanup, or combined verify+finish command "
    "(clearing all steps collapses the CLI checklist while work is still visibly running). Run tab cleanup or "
    "secondary writes in the preceding turn while the active step is still in_progress, and only mark "
    "all steps done/skipped in the final turn after all work, verifications, and cleanup have completed, when the "
    "only other tool call(s) in that turn are strictly the fast local $ROUTER_RUN_DIR/final-report.md write + "
    "agy finish (never spend a standalone turn only for update_steps)."
)
AGY_PR_MERGE = (
    "PR Push and Merge Policy (Two-Way vs. One-Way Doors): classify every push, PR, or merge first. "
    "Two-Way Doors (easily reversible with git revert, no permanent side effects) auto-push and merge without asking. "
    "One-Way Doors (irreversible, data loss, public API/auth/IAM/security/billing changes, destructive DB/IaC changes, "
    "--force history rewrites, secrets/keys/audit logging) must STOP without pushing or merging and hold via "
    "agy finish --state NEEDS_INPUT with the 5-point plain-English warning (what it does, why it is a one-way door, "
    "real-world impact, rollback path, and explicit 'yes' confirmation)."
)
AGY_LINES = (AGY_EXPEDIENT, AGY_WHOLE, AGY_LEARN, AGY_HOLD, AGY_ANSWER, AGY_PROGRESS, AGY_REPORT, AGY_PARALLEL,
             AGY_PR_MERGE) + AGY_FAST
# When agy_rules_budget() confirms all critical rules are installed and inside agy's rules budget,
# a task gets this compact pointer instead of repeating the full rule prose on every prompt.
AGY_RULES_INLINE = ("Your standing agy rules are loaded inline in full (answer-questions-first, task-progress, "
                    "report-to-router, whole-task, parallel-execution, learned-fast-execution, "
                    "pr-merge-policy, router-skills-index): follow them exactly, including Two-Way vs. One-Way Door "
                    "push/merge guardrails, live update_steps progress, parallel independent calls, stdout under ~4 KB "
                    "(pipe ad-hoc commands to `| outcap`; use parallel `read_file` for source ranges), "
                    "no repeated read-only checks or manage_task polling, and one final report through agy finish. "
                    "On-demand topic skills live in ~/.gemini/config/skills: read the matching skill first.")
AGY_LINES_COMPACT = (AGY_EXPEDIENT, AGY_WHOLE, AGY_HOLD, AGY_REPORT, AGY_RULES_INLINE)


def agy_standing_lines(cwd=None):
    """The standing lines a task prompt carries: compact when the critical rules are guaranteed inline for cwd."""
    try:
        return AGY_LINES_COMPACT if agy_rules_budget(cwd)["inline_ok"] else AGY_LINES
    except Exception:
        return AGY_LINES


# Concise prompt-level lookup execution discipline injected on kind=="lookup" tasks.
AGY_LOOKUP_FAST = (
    "Lookup efficiency target: finish in 2-5 turns, <120s, and <15k output tokens with concise reasoning. "
    "On turn 1, batch saved auth reuse + ALL authoritative API/log queries into ONE Python script "
    "in parallel with any needed schema/skill reads (never waste turn 1 on `ls`, and never serialize API queries "
    "after a slow browser scroll — join rows locally in Python). "
    "If a structured lookup digest exceeds 4 KB (or `| outcap` prints `Full: <path> (read_file)`), inspect the full "
    "digest in ONE `read_file` call (up to 46 KB / 800 lines) — NEVER run serial follow-up Python scripts to re-slice "
    "truncated `| outcap` output. "
    "For SPA portals, open with `background: false` and chain grid load + row click -> await panel load -> detail "
    "extraction inside ONE async `run_script` (never split clicks/panels across turns). Render multi-KB (>2 KB) "
    "audit/review Markdown files in Python in the same turn as closing tabs — NEVER hand-write them via `write_file`."
)


def agy_spawn_supervise(task):
    """Spawn `routerctl agy supervise <task>` detached and record its pid on the task record."""
    senv = {k: v for k, v in os.environ.items() if k not in SESSION_VARS + ("ROUTER_WORKER",)}
    senv.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    with open(AGY_TASKS / f"{task}.log", "a", encoding="utf-8") as log:
        proc = subprocess.Popen([sys.executable, _rc_entry(), "agy", "supervise", str(task)],
                                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True, env=senv)
    agy_task_update(task, pid=proc.pid)
    return proc.pid


def agy_process_launch_queue():
    """Spawn queued agy tasks (`state/agy-tasks/<task>.start.json`) from the daemon's process tree so
    Windows `agy run_command` job-object cleanup cannot kill the detached supervisor (SUPERVISOR_GONE)."""
    if not AGY_TASKS.is_dir():
        return 0
    spawned = 0
    for req_path in sorted(AGY_TASKS.glob("*.start.json")):
        req = load(req_path) or {}
        try:
            req_path.unlink()
        except OSError:
            continue  # another pass already claimed it
        task = int(req.get("task") or 0)
        if not task:
            continue
        rec = load(AGY_TASKS / f"{task}.json") or {}
        if rec.get("state") != "running":
            continue
        if rec.get("pid") and pid_alive(rec.get("pid")):
            continue
        pid = agy_spawn_supervise(task)
        daemon_log(f"agy task {task}: daemon spawned supervise (pid {pid}) from launch queue")
        spawned += 1
    return spawned


def agy_tasks(open_only=True):
    """The agy tasks the router runs itself, oldest first; open_only: those it has not reported to the operator yet."""
    out = [load(p) for p in AGY_TASKS.glob("*.json") if p.stem.isdigit()] if AGY_TASKS.is_dir() else []
    return sorted((t for t in out if t and not (open_only and t.get("reported"))), key=lambda t: t["task"])


def agy_task_update(task, **changes):
    with lock():
        path = AGY_TASKS / f"{task}.json"
        rec = load(path) or {"task": int(task)}
        rec.update(changes)
        save(path, rec)
    return rec


_AGY_RUN_INDEX = {}  # run folder name -> [run.json mtime_ns, worker key]


def _agy_run_index_path():
    return AGY_RUNS / ".index.json"


def agy_key_runs(key):
    """The run folders of one key's agy runs, oldest first. a cached folder -> worker index replaces reading
    up to 300 run.json files on every stall check and report; only new folders are read."""
    try:
        names = sorted((n for n in os.listdir(AGY_RUNS) if not n.startswith(".")), reverse=True)[:300]
    except OSError:
        return []
    idx = _AGY_RUN_INDEX.setdefault(str(AGY_RUNS), {})
    if not idx:
        idx.update({k: v for k, v in (load(_agy_run_index_path(), {}) or {}).items()
                    if isinstance(v, list) and len(v) == 2})
    dirty = False
    found = []
    for n in names:
        try:
            sig = (AGY_RUNS / n / "run.json").stat().st_mtime_ns
        except OSError:
            continue  # not a run folder (yet)
        hit = idx.get(n)
        if hit and hit[0] == sig:
            w = hit[1]
        else:
            meta = load(AGY_RUNS / n / "run.json")
            if not isinstance(meta, dict):
                continue
            w = str(meta.get("worker") or "")
            idx[n] = [sig, w]
            dirty = True
        if w == key:
            found.append(AGY_RUNS / n)
    if dirty:
        keep = set(names)
        for n in [n for n in idx if n not in keep]:
            idx.pop(n, None)
        try:
            save(_agy_run_index_path(), idx)
        except OSError:
            pass
    return sorted(found, key=lambda d: d.name)


# run-log retention. Run folders grew to 185 folders / 380 MB, almost all raw API payloads workers saved in
# their run folder. The newest AGY_RUNS_KEEP_MIN runs and the runs of running tasks are never touched. Older runs lose
# large non-core files (raw payloads) past AGY_RUNS_SLIM_DAYS or while the folder is over AGY_RUNS_MAX_MB, and whole
# folders past AGY_RUNS_KEEP_DAYS are removed. The evaluation history stays in state/learnings.jsonl.
AGY_RUNS_KEEP_MIN = int(os.environ.get("ROUTER_AGY_RUNS_KEEP_MIN") or 40)
AGY_RUNS_SLIM_DAYS = float(os.environ.get("ROUTER_AGY_RUNS_SLIM_DAYS") or 7)
AGY_RUNS_KEEP_DAYS = float(os.environ.get("ROUTER_AGY_RUNS_KEEP_DAYS") or 45)
AGY_RUNS_MAX_MB = float(os.environ.get("ROUTER_AGY_RUNS_MAX_MB") or 300)
AGY_RUNS_SLIM_BYTES = 1_000_000
AGY_RUN_CORE_FILES = frozenset({"run.json", "events.jsonl", "transcript.txt", "result.json", "eval.json", "prompt.txt",
                                "final-report.md", "final-report.json", "health.json", "waiting.json"})


def agy_prune_runs(now=None, dry_run=False):
    """Apply the run-log retention policy. Returns {"removed": [...], "slimmed": [...], "freed": bytes, "total": bytes}."""
    now = time.time() if now is None else float(now)
    out = {"removed": [], "slimmed": [], "freed": 0, "total": 0}
    if not AGY_RUNS.is_dir():
        return out
    live = set()
    for t in agy_tasks(open_only=False):
        if t.get("state") == "running":
            live.update(str(Path(r).name) for r in (t.get("runs") or []) if r)
            if t.get("run_dir"):
                live.add(Path(t["run_dir"]).name)
            live.update(d.name for d in agy_key_runs(t.get("key", ""))[-2:])
    runs = []
    for d in sorted(p for p in AGY_RUNS.iterdir() if p.is_dir() and not p.name.startswith(".")):
        files, size = [], 0
        for f in d.rglob("*"):
            try:
                if f.is_file():
                    n = f.stat().st_size
                    files.append((f, n))
                    size += n
            except OSError:
                pass
        try:
            mtime = d.stat().st_mtime
        except OSError:
            continue
        runs.append({"dir": d, "files": files, "size": size, "mtime": mtime})
    out["total"] = sum(r["size"] for r in runs)
    protected = {r["dir"].name for r in runs[-AGY_RUNS_KEEP_MIN:]} | live
    candidates = [r for r in runs if r["dir"].name not in protected]  # oldest first

    def slim(r):
        freed = 0
        for f, n in r["files"]:
            if n >= AGY_RUNS_SLIM_BYTES and f.name not in AGY_RUN_CORE_FILES:
                if not dry_run:
                    try:
                        f.unlink()
                    except OSError:
                        continue
                freed += n
        if freed:
            r["size"] -= freed
            r["files"] = [(f, n) for f, n in r["files"] if not (n >= AGY_RUNS_SLIM_BYTES and f.name not in AGY_RUN_CORE_FILES)]
            out["slimmed"].append(r["dir"].name)
            out["freed"] += freed
        return freed

    for r in candidates:
        age_days = (now - r["mtime"]) / 86400
        if age_days >= AGY_RUNS_KEEP_DAYS:
            if not dry_run:
                shutil.rmtree(r["dir"], ignore_errors=True)
            out["removed"].append(r["dir"].name)
            out["freed"] += r["size"]
            r["size"] = 0
        elif age_days >= AGY_RUNS_SLIM_DAYS:
            slim(r)
    total = sum(r["size"] for r in runs)
    for r in candidates:  # still over the size cap: slim the oldest runs first
        if total <= AGY_RUNS_MAX_MB * 1_000_000:
            break
        total -= slim(r)
    out["total_after"] = total
    return out


def cmd_agy_prune_runs(a):
    res = agy_prune_runs(dry_run=a.dry_run)
    verb = "would free" if a.dry_run else "freed"
    print(f"PRUNE agy-runs: {len(res['removed'])} old folders removed, {len(res['slimmed'])} folders slimmed, {verb} "
          f"{res['freed'] // 1_000_000} MB ({res['total'] // 1_000_000} MB -> {res.get('total_after', 0) // 1_000_000} MB)")


AGY_HOUSEKEEP = {"items": 0.0, "runs": 0.0, "worktrees": 0.0}


def daemon_housekeeping(now=None):
    """archive closed items every 10 minutes, prune stale merged git worktrees every 30 minutes,
    and apply run-log retention every 6 hours (daemon only)."""
    now = time.time() if now is None else now
    if now - AGY_HOUSEKEEP["items"] >= 600:
        AGY_HOUSEKEEP["items"] = now
        n = archive_closed_items(now=now)
        if n:
            daemon_log(f"archived {n} closed item(s) to {items_archive_dir()}")
    if now - AGY_HOUSEKEEP["worktrees"] >= 1800:
        AGY_HOUSEKEEP["worktrees"] = now
        seen_repos = set()
        for proj in (load(PROJECTS, []) or []):
            pstr = str((proj or {}).get("path") or "").strip()
            if not pstr:
                continue
            p = Path(pstr)
            if not (p / ".worktrees").is_dir():
                continue
            key = os.path.normcase(str(p.resolve()))
            if key in seen_repos:
                continue
            seen_repos.add(key)
            pruned = agy_prune_stale_worktrees(p)
            if pruned:
                daemon_log(f"pruned {len(pruned)} stale worktree(s) in {p.name}: {', '.join(pruned)}")
    if now - AGY_HOUSEKEEP["runs"] >= 6 * 3600:
        AGY_HOUSEKEEP["runs"] = now
        res = agy_prune_runs(now=now)
        if res["removed"] or res["slimmed"]:
            daemon_log(f"agy-runs retention: removed {len(res['removed'])}, slimmed {len(res['slimmed'])}, "
                       f"freed {res['freed'] // 1_000_000} MB")


def agy_task_words(t):
    """What the operator is told about a finished agy task the router ran."""
    head = {"done": "DONE", "failed": "FAILED", "ended": "ENDED"}.get(t.get("state"), "RUNNING")
    took = f"{int(t['finished'] - t['started']) // 60} min {int(t['finished'] - t['started']) % 60} s" \
        if t.get("finished") and t.get("started") else "?"
    eng = engine_name()
    mark = f"{COLORS[t['color']][1]} " if t.get("color") in COLORS else ""
    lines = [f"{mark}agy {task_ref(t['task'], t.get('title', ''))}: {head}"]
    if eng == "claude":
        lines.append("This is agy's own answer. No Claude worker checked it.")
    lines += [*([f"agy's own final report (agy finish): {t['final_state']}"] if t.get("final_state") else
                ["agy sent no final report with agy finish: the answer is its last message."]
                if t.get("state") == "done" else []),
              f"agy model: {t.get('agy_model') or 'default'} · took {took} · runs: {len(t.get('runs') or [])}"
              + (f" (run once more after it {t.get('first_status', 'failed').lower()})" if t.get("retries") else "")
              + f" · folder agy worked in: {t.get('cwd', '')}"]
    if t.get("worktree"):
        lines.append(f"Git worktree: {t['worktree']} (branch {t.get('branch', '')})")
    if t.get("run_dir"):
        lines.append(f"Run folder: {t['run_dir']} (transcript.txt has every step)")
    ev_summary = t.get("eval") or (load(Path(t["run_dir"]) / "eval.json") if t.get("run_dir") else None)
    if isinstance(ev_summary, dict) and ev_summary.get("eval_status"):
        lines.append(agy_eval_line(ev_summary))
    if t.get("window", "").startswith("failed"):
        lines.append(f"agy's console did not open ({t['window']}); agy ran without it.")
    if t.get("state") == "done":
        lines += ["", "agy's answer:", (t.get("response") or "(agy gave no answer text)").strip()]
    elif t.get("state") == "ended":
        lines += ["", "agy's console was closed before agy finished, so it was not started again."]
    elif t.get("state") == "failed":
        lines += ["", f"agy did not finish: {t.get('note') or t.get('status')}."]
        if t.get("last_event"):
            lines.append(f"The last thing agy did: {clip(t['last_event'], 300)}")
    if t.get("unsent"):
        lines += ["", f"Work added with agy add that agy never got: {clip(' '.join(t['unsent'].split()), 300)}"]
    return "\n".join(lines)


def agy_prune_stale_worktrees(repo_dir):
    """Safely prune finished, clean, already-merged .worktrees/agy-task-* worktrees so repo walks never bloat.
    Never removes active/running, dirty, unmerged, or current-directory worktrees."""
    pruned = []
    try:
        repo = Path(repo_dir).resolve()
        wt_root = repo / ".worktrees"
        if not wt_root.is_dir():
            return pruned
        try:
            cur_cwd = Path.cwd().resolve()
        except OSError:
            cur_cwd = None
        active_ids = {int(t.get("task") or 0) for t in agy_tasks(open_only=False)
                      if str(t.get("state") or "") in ("running", "waiting", "queued")}
        rc_main, _ = run("git", "-C", str(repo), "rev-parse", "--verify", "main", timeout=10)
        base_ref = "main" if rc_main == 0 else "HEAD"
        now = time.time()
        for entry in sorted(wt_root.iterdir()):
            if not entry.is_dir():
                continue
            m = re.match(r"^agy-task-(\d+)$", entry.name)
            if not m:
                continue
            tid = int(m.group(1))
            if tid in active_ids:
                continue
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if cur_cwd is not None:
                cur_n = os.path.normcase(str(cur_cwd))
                res_n = os.path.normcase(str(resolved))
                if cur_n == res_n or cur_n.startswith(res_n + os.sep):
                    continue
            trec = load(AGY_TASKS / f"{tid}.json") or {}
            tstate = str(trec.get("state") or "")
            if tstate in ("running", "waiting", "queued"):
                continue
            if not tstate:
                try:
                    if (now - entry.stat().st_mtime) < 300:
                        continue
                except OSError:
                    continue
            rc_st, out_st = run("git", "-C", str(resolved), "status", "--porcelain", timeout=10)
            if rc_st != 0 or out_st.strip():
                continue
            rc_hd, out_hd = run("git", "-C", str(resolved), "rev-parse", "HEAD", timeout=10)
            head_sha = out_hd.strip()
            if rc_hd != 0 or not head_sha:
                continue
            rc_anc, _ = run("git", "-C", str(repo), "merge-base", "--is-ancestor", head_sha, base_ref, timeout=10)
            if rc_anc != 0:
                continue
            rc_rm = 1
            for rm_try in range(1):
                rc_rm, _ = run("git", "-C", str(repo), "worktree", "remove", str(resolved), timeout=20)
                if rc_rm == 0:
                    break
            if rc_rm == 0:
                run("git", "-C", str(repo), "branch", "-d", entry.name, timeout=10)
                pruned.append(entry.name)
        if pruned:
            run("git", "-C", str(repo), "worktree", "prune", timeout=10)
    except Exception:
        pass
    return pruned


def agy_run_observed_model(run_dir):
    """Return the first concrete non-empty model recorded in a run's events.jsonl (or ""), for pinning follow-up
    runs and --continues tasks so a later AGY_SETTINGS change (e.g. to Orchestrator Plan Mode) never drifts mid-task."""
    if not run_dir:
        return ""
    evp = Path(run_dir) / "events.jsonl"
    if not evp.is_file():
        return ""
    for line in read(evp).splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict) or ev.get("event") != "agy_log":
            continue
        entry = ev.get("entry") or {}
        m = str(entry.get("model") or "").strip()
        if m:
            return resolve_agy_model(m) or m
    return ""


def cmd_agy_task(a):
    setup_dirs()
    AGY_TASKS.mkdir(parents=True, exist_ok=True)
    raw_prompt = sys.stdin.read().strip() if not sys.stdin.isatty() else ""
    if not raw_prompt:
        sys.exit("agy task needs agy's prompt on stdin")
    prompt = raw_prompt
    if not agy_bin().exists():
        sys.exit(f"agy not found at {agy_bin()}")
    earlier = {}
    if a.continues:  # the operator's answer to items agy held goes back to agy, in the same conversation
        earlier = load(AGY_TASKS / f"{a.continues}.json") or {}
        if not earlier.get("conversation_id"):
            sys.exit(f"agy task {a.continues} has no agy conversation to continue"
                     + (f" ({earlier['state']})" if earlier.get("state") else " (no such agy task)")
                     + ". Send a new agy task naming it, with all of the work in one prompt.")
        if earlier.get("state") == "running":
            sys.exit(f"agy task {a.continues} is still running: send the answer with ./bin/routerctl agy add {a.continues}")
        prompt = (f"This continues agy task {a.continues} ({earlier.get('title', '')}), in the same conversation. The "
                  f"operator's answer or the added work is below; finish every step of that task that waited on it, and "
                  f"report the whole task's result.\n\n{prompt}")
        if not a.project and not a.cwd:
            a.cwd = earlier.get("cwd", "")
    if a.project:
        proj = resolve_project(a.project)
        cwd, project = Path(proj["path"]), proj["name"]
    elif a.cwd:
        cwd = Path(a.cwd).expanduser().resolve()
        project = cwd.name
    else:
        sys.exit("agy task needs --project <project> or --cwd <folder>: the folder agy works in")
    if not cwd.is_dir():
        sys.exit(f"no folder {cwd}")
    kind = a.kind or guess_kind(prompt)
    standing = agy_standing_lines(cwd)
    missing = [line for line in standing if line not in prompt]
    if kind == "lookup" and AGY_LOOKUP_FAST not in prompt:
        missing.append(AGY_LOOKUP_FAST)
    prompt = f"{prompt}\n\n" + "\n".join(missing) if missing else prompt
    # pin the concrete execution model on every agy task (and inherit it on --continues) so a
    # later change to AGY_SETTINGS (e.g. switching to Orchestrator Plan Mode) never causes mid-task model drift or
    # PreToolUse Plan-Mode hook denials on follow-ups (agy add / retry / --continues).
    chosen_model = resolve_agy_model(a.model) if a.model else ""
    inherited_model = ""
    if not chosen_model and earlier:
        cand = earlier.get("model") or (earlier.get("agy_model") if earlier.get("agy_model") not in ("", "default") else "")
        if not cand:
            cand = agy_run_observed_model(earlier.get("run_dir"))
        cand_res = resolve_agy_model(cand) if cand else ""
        inherited_model = agy_non_plan_model(cand_res) if cand_res and not earlier.get("model") else cand_res
    if chosen_model:
        agy_model, why = chosen_model, "named for this task"
    elif inherited_model:
        agy_model, why = inherited_model, f"pinned from continued task {a.continues}"
    else:
        agy_model, why = agy_kind_model(track_outcomes(track_load()), kind)
    model = chosen_model or inherited_model or (resolve_agy_model(agy_model) if agy_model not in ("", "default") else "")
    if a.dry_run:
        print(f"DRY_RUN agy task, kind {kind}: nothing recorded, agy not started\nAGY_MODEL {agy_model}: {why}\n"
              f"PROMPT:\n{prompt}")
        return
    with lock():
        task = next_id("next_task")
    title = task_title(a.title) or task_title(raw_prompt) or task_title(earlier.get("title", ""))
    key = f"router-task{task}"
    worktree_dir, branch, repo_dir = "", "", ""
    if getattr(a, "worktree", False):
        code, top = run("git", "-C", str(cwd), "rev-parse", "--show-toplevel")
        if code != 0 or not top.strip():
            sys.exit(f"--worktree requires a git repository ({cwd} is not a git repo)")
        repo_dir = top.strip()
        agy_prune_stale_worktrees(repo_dir)
        branch = f"agy-task-{task}"
        wt_path = Path(repo_dir) / ".worktrees" / branch
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        rc_wt, out_wt = run("git", "-C", repo_dir, "worktree", "add", "-b", branch, str(wt_path), timeout=30)
        if rc_wt != 0:
            sys.exit(f"git worktree add failed for {wt_path}: {out_wt.strip()}")
        cwd, worktree_dir = wt_path, str(wt_path)
    ensure_trusted_under_root([p for p in (repo_dir, cwd) if p])
    color = pick_color()
    write(TASKS / f"{task}.md", prompt + "\n")
    no_sh = bool(getattr(a, "no_self_heal", False))
    sh_for = int(getattr(a, "self_heal_for", 0) or 0)
    is_sh = bool(sh_for)
    if is_sh:
        no_sh = True
    task_timeout = max(0.0, float(getattr(a, "timeout", 0) or 0))
    agy_task_update(task, title=title, kind=kind, project=project, cwd=str(cwd), model=model, agy_model=agy_model,
                    key=key, color=color, worktree=worktree_dir, branch=branch, repo=repo_dir,
                    idle=a.idle, timeout=task_timeout, state="running", started=time.time(), runs=[], retries=0,
                    sensitive=a.sensitive, kept=0,
                    **({"no_self_heal": True} if no_sh else {}),
                    **({"self_heal": True, "self_heal_for": sh_for} if is_sh else {}),
                    **({"continues": a.continues, "conversation": earlier["conversation_id"]}
                       if earlier else {}))
    use_daemon = False
    track_update(task, title=title, worker="agy", project=project, model="none", effort="none", kind=kind,
                 kind_source="router" if a.kind else "guessed", agy=True, agy_model=agy_model, checked=False,
                 **({"sensitive": True} if a.sensitive else {}), dispatched=time.time(), source="router-agy")
    spawned_pid = 0
    if use_daemon:
        start_req = AGY_TASKS / f"{task}.start.json"
        save(start_req, {"task": task, "key": key, "enqueued": time.time()})
        q_end = time.time() + 8.0
        while time.time() < q_end:
            rec = load(AGY_TASKS / f"{task}.json") or {}
            if rec.get("pid") and not start_req.exists():
                spawned_pid = int(rec["pid"])
                break
            if rec.get("state") != "running":
                break
            time.sleep(0.2)
        if not spawned_pid:
            try:
                start_req.unlink()
                claimed = True
            except OSError:
                claimed = False
            if not claimed:
                # Daemon just unlinked start_req; allow a brief moment for pid to be recorded.
                w_end = time.time() + 1.0
                while time.time() < w_end:
                    rec = load(AGY_TASKS / f"{task}.json") or {}
                    if rec.get("pid"):
                        spawned_pid = int(rec["pid"])
                        break
                    time.sleep(0.1)
    if not spawned_pid:
        agy_spawn_supervise(task)
    mark = f"{COLORS[color][1]} " if color in COLORS else ""
    print(f"AGY_TASK {task} ({title}) agy_model={agy_model} folder={cwd}" + (f" color={color}" if color else "")
          + (f" worktree={worktree_dir}" if worktree_dir else ""))
    print(f"AGY_MODEL {agy_model}: {why}")
    if color in COLORS:
        print(f"COLOR {mark}{color} window")
    if earlier:
        print(f"CONTINUES agy task {a.continues} in the same agy conversation ({earlier['conversation_id']})")
    end, window, run_dir = time.time() + 45, "", None  # the console window: confirmed, or why not
    while time.time() < end and not window:
        rec = load(AGY_TASKS / f"{task}.json") or {}
        runs = agy_key_runs(key)
        run_dir = runs[0] if runs else None
        window = (load(run_dir / "run.json") or {}).get("window", "") if run_dir else ""
        if not window and rec.get("state") != "running":
            window = rec.get("window") or "not known: the run ended before it said"
        if not window:
            time.sleep(min(0.5, AGY_POLL))
    win_title = agy_console_title(run_dir, key=key, task=task, title=title, color=color)
    if window.startswith(("opened", "reused")):
        print(f"WINDOW opened: agy's own console, titled \"{win_title}\", in the background")
    elif window.startswith("starting"):
        print(f"WINDOW {window}: Terminal opened agy's console window, but its shell has not started it yet; agy starts "
              f"in it as soon as it does (it waits up to {int(AGY_WINDOW_WAIT // 60)} minutes), never headless")
    else:
        replay_hint = f"; the operator can replay it with: open {run_dir / 'watch.command'}" if run_dir else ""
        print(f"WINDOW {window or 'not confirmed within 45 s'}: agy runs without its console{replay_hint}")
    if run_dir:
        print(f"Run folder: {run_dir}")
    print(f"agy works on it now. The watch prints `AGY {task} agy DONE`, `FAILED` or `ENDED` when it ends; then run "
          f"./bin/routerctl agy report {task} and tell the operator agy's result.")


def agy_task_stopped(task):
    """True once `agy stop <task>` has marked the task STOPPED so runner and supervisor never misclassify
    an operator stop as CRASHED, retry a stopped task, overwrite STOPPED with FAILED, or trigger false self-heal."""
    if not task:
        return False
    rec = load(AGY_TASKS / f"{task}.json") or {}
    return rec.get("status") == "STOPPED"


def _terminate_pid_if_matches(pid, required_tokens):
    """Terminate `pid` only if alive, not self/parent, and its command line contains every token in `required_tokens`."""
    try:
        p = int(pid)
    except (TypeError, ValueError):
        return False
    if p <= 0 or p in (os.getpid(), os.getppid()) or not pid_alive(p):
        return False
    rc, out = run("ps", "-ww", "-p", str(p), "-o", "command=", timeout=5)
    cmd = out.strip() if rc == 0 else ""
    if not cmd or not all(tok in cmd for tok in required_tokens):
        return False
    try:
        os.kill(p, signal.SIGTERM)
        return True
    except OSError:
        return False


def agy_stop_abandoned_run(run_dir, why):
    """If `agy run` exited abnormally without writing result.json or a terminal final-report.json, write `stop` to its
    run folder so a still-running agy console cleanly exits instead of blocking a retry or running orphaned after FAILED."""
    if not run_dir:
        return False
    rd = Path(run_dir)
    if not rd.is_dir() or (rd / "result.json").exists() or (rd / "stop").exists() or agy_final_done(rd):
        return False
    write(rd / "stop", why or "agy run exited without a result")
    return True


def agy_retire_abandoned_run(key, abandoned, status_label, wait=6.0):
    """Stop an abandoned run before supervisor retry so a reused console window yields cleanly (or opens fresh if wedged)."""
    ab = Path(abandoned) if abandoned else None
    if ab and ab.is_dir() and not (ab / "stop").exists():
        write(ab / "stop", f"superseded by retry after {status_label}")
    win_state = AGY_WINS / f"{key}.json"

    def _mark_closing():
        with agy_win_lock(key):
            st_w = load(win_state) or {}
            if st_w and not st_w.get("closing"):
                save(win_state, {**st_w, "closing": True})

    if status_label == "NO_CONSOLE":
        _mark_closing()
        return
    if ab and ab.is_dir():
        ab_pid = read(ab / "agy.pid").strip() if (ab / "agy.pid").exists() else ""
        if ab_pid and pid_alive(ab_pid):
            end_wait = time.time() + float(wait)
            while time.time() < end_wait and not (ab / "agy.exit").exists() and pid_alive(ab_pid):
                time.sleep(min(0.2, AGY_POLL))
            if pid_alive(ab_pid) and not (ab / "agy.exit").exists():
                _mark_closing()


def _agy_supervise_eval(task, rec, me, code_mtime):
    """Evaluate a finished agy task using the latest on-disk routerctl.py if it was upgraded while the task ran
    (prevents long-running supervisors from evaluating/self-healing with stale in-memory evaluator code)."""
    try:
        disk_mtime = Path(me).stat().st_mtime_ns
    except OSError:
        disk_mtime = code_mtime
    if disk_mtime != code_mtime:
        try:
            me_p = Path(me)
            eval_entry = me_p.with_name("_rc.py") if me_p.name == "routerctl.py" and me_p.with_name("_rc.py").is_file() else me_p
            p = subprocess.run(
                [sys.executable, str(eval_entry), "eval", str(task), "--recheck", "--self-heal", "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=90,
                
            )
            if p.returncode == 0 and p.stdout.strip().startswith("{"):
                return json.loads(p.stdout)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            daemon_log(f"fresh eval subprocess fallback for task {task}: {exc}")
    return agy_evaluate_task(task, rec=rec, write_eval=True, append_learning=True, run_self_heal=True)


def _pty_run_capture(cmd_args, env=None, timeout=30.0):
    """Run a POSIX subprocess attached to a PTY and capture output without blocking forever on macOS/Darwin PTYs
    after the child exits."""
    import pty as _pty_mod
    import select as _sel_mod
    m_fd, s_fd = _pty_mod.openpty()
    pr = subprocess.Popen(cmd_args, stdin=s_fd, stdout=s_fd, stderr=s_fd, env=env, close_fds=True)
    os.close(s_fd)
    buf = []
    deadline = time.time() + float(timeout)
    try:
        while time.time() < deadline:
            rlist, _, _ = _sel_mod.select([m_fd], [], [], 0.1)
            if rlist:
                try:
                    ch = os.read(m_fd, 4096)
                except OSError:
                    break
                if not ch:
                    break
                buf.append(ch)
            elif pr.poll() is not None:
                if _sel_mod.select([m_fd], [], [], 0.05)[0]:
                    try:
                        ch = os.read(m_fd, 4096)
                        if ch:
                            buf.append(ch)
                            continue
                    except OSError:
                        pass
                break
    finally:
        os.close(m_fd)
        if pr.poll() is None:
            pr.kill()
    return pr.wait(timeout=10), b"".join(buf)


def agy_collect_run_followups(run_dir, initial_prompt="", task=0, consume_pending=False):
    """extract all live operator follow-ups from a prior run in chronological order:
    (1) `agy add` / operator answer `resume` events in run_dir/events.jsonl,
    (2) direct operator `<USER_REQUEST>` entries typed into the console (events.jsonl + transcript_full.jsonl),
    (3) any unconsumed pending messages in AGY_TASKS/<task>.add.md."""
    def _norm(s):
        return " ".join(str(s or "").split())

    def _clean(raw):
        txt = _agy_unwrap_user_request(raw)
        if not txt or _agy_is_bare_compact_command(txt):
            return ""
        txt = re.sub(r"^/compact\s+", "", txt, flags=re.I).strip()
        return txt

    init_clean = _clean(initial_prompt)
    init_norm = _norm(init_clean)
    nudge_norm = _norm(AGY_NUDGE)
    seen = set()
    followups = []

    def _add(source, raw_text):
        txt = _clean(raw_text)
        nt = _norm(txt)
        if not nt or nt in seen:
            return
        if init_norm and (nt == init_norm or (len(init_norm) > 80 and nt.startswith(init_norm[:180]))):
            return
        if nudge_norm and nt == nudge_norm:
            return
        seen.add(nt)
        followups.append({"source": source, "text": txt})

    rd = Path(run_dir) if run_dir else None
    seen_indices = set()
    min_step_idx = None
    if rd and (rd / "events.jsonl").is_file():
        for line in read(rd / "events.jsonl").splitlines():
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if not isinstance(ev, dict):
                continue
            kind = ev.get("event")
            if kind == "resume":
                if ev.get("why") == "agy ended its turn without its final report":
                    continue
                _add("agy add", ev.get("prompt") or "")
            elif kind == "agy_log":
                e = ev.get("entry") or {}
                if not isinstance(e, dict):
                    continue
                idx = e.get("step_index")
                if isinstance(idx, int):
                    seen_indices.add(idx)
                    min_step_idx = idx if min_step_idx is None else min(min_step_idx, idx)
                if e.get("type") == "USER_INPUT":
                    _add("console", e.get("content") or "")
    tpath = agy_run_transcript_path(rd) if rd and rd.is_dir() else None
    if tpath and tpath.is_file():
        run_meta = (load(rd / "run.json") or {}) if rd else {}
        continued = bool(run_meta.get("conversation"))
        found_init_step = not continued
        for line in read(tpath).splitlines():
            if not line.strip():
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if not isinstance(e, dict):
                continue
            idx = e.get("step_index")
            if isinstance(idx, int) and idx in seen_indices:
                if e.get("type") == "USER_INPUT":
                    found_init_step = True
                continue
            if e.get("type") != "USER_INPUT":
                continue
            txt = _clean(e.get("content") or "")
            nt = _norm(txt)
            if not found_init_step:
                if init_norm and (nt == init_norm or (len(init_norm) > 80 and nt.startswith(init_norm[:180]))):
                    found_init_step = True
                continue
            if min_step_idx is not None and isinstance(idx, int) and idx < min_step_idx:
                continue
            _add("console", txt)
    if task:
        pending = agy_take_added(task) if consume_pending else (read(AGY_TASKS / f"{task}.add.md").strip() if (AGY_TASKS / f"{task}.add.md").exists() else "")
        if pending:
            _add("agy add", pending)
    return followups


def agy_prepare_retry(task, prompt, orig_cid, first_out):
    """prepare (retry_prompt, retry_cid, followups) for a retry after a genuine failure.
    Carries forward every live operator follow-up (both `agy add` and direct console `<USER_REQUEST>` messages)
    and resumes the prior conversation via `--conversation` when the prior conversation is healthy and resumable."""
    run_dir = first_out.get("run_dir") or ""
    followups = agy_collect_run_followups(run_dir, initial_prompt=prompt, task=task, consume_pending=True)
    run1_cid = str(first_out.get("conversation_id") or "").strip()
    status = str(first_out.get("status") or "")
    note = str(first_out.get("note") or "")
    can_resume = False
    if run1_cid and status in ("CRASHED", "HUNG", "TIMEOUT"):
        tpath = AGY_HOME / "brain" / run1_cid / ".system_generated" / "logs" / "transcript_full.jsonl"
        if tpath.is_file():
            try:
                can_resume = '"PLANNER_RESPONSE"' in read(tpath)
            except OSError:
                can_resume = False
    followup_block = ""
    if followups:
        lines = ["## Operator follow-ups from the prior run (carry these forward — do not drop them)"]
        for idx, fu in enumerate(followups, 1):
            label = "typed in console" if fu["source"] == "console" else "sent via agy add"
            lines.append(f"{idx}. ({label}): {fu['text']}")
        followup_block = "\n".join(lines)
    if can_resume:
        retry_prompt = (
            f"The previous run stopped unexpectedly ({status}" + (f": {note}" if note else "") + "). "
            "Resume from where you left off in this conversation, verify current workspace state, "
            "and complete all remaining steps of the task."
        )
        if followup_block:
            retry_prompt = f"{retry_prompt}\n\n{followup_block}"
        return retry_prompt, run1_cid, followups
    retry_prompt = f"{prompt}\n\n{followup_block}" if followup_block else prompt
    return retry_prompt, orig_cid, followups


def cmd_agy_supervise(a):
    """The background side of `agy task`: runs agy until the task ends, then records and announces the result."""
    task, me_src, me = a.task, str(Path(__file__).resolve()), _rc_entry()
    try:
        code_mtime = Path(me_src).stat().st_mtime_ns
    except OSError:
        code_mtime = 0
    rec = load(AGY_TASKS / f"{task}.json") or {}
    if not rec:
        sys.exit(f"no agy task {task}")
    if rec.get("status") == "STOPPED" or rec.get("state") == "ended":
        return
    prompt = read(TASKS / f"{task}.md").strip()
    env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
           "ROUTER_WORKER": rec["key"], "ROUTER_AGY_DIRECT": "1"}
    runs = []

    def one(text, cid=""):
        if agy_task_stopped(task):
            return {"status": "ENDED", "note": "stopped by the operator"}
        before = set(agy_key_runs(rec["key"]))
        rec_model = resolve_agy_model(rec.get("model"))
        rec_timeout = max(0.0, float(rec.get("timeout") or 0))
        cmd = [sys.executable, me, "agy", "run", "--dangerously-skip-permissions", "--task", str(task), "--cwd", rec["cwd"], "--idle", str(rec["idle"]),
               "--timeout", str(rec_timeout)] + (["--model", rec_model] if rec_model else []) \
            + (["--conversation", cid] if cid else []) + ["-"]
        sub_timeout = (rec_timeout + 900 + AGY_WAIT_MAX) if rec_timeout > 0 else None
        try:
            p = subprocess.run(cmd, input=text, capture_output=True, text=True, encoding="utf-8", errors="replace",
                               env=env, timeout=sub_timeout,
                               start_new_session=True)  # no blind 30m kill; operator waits
            out, why = json.loads(p.stdout.strip() or "{}"), f"exit {p.returncode}: {clip(p.stderr.strip(), 400)}"
        except (subprocess.TimeoutExpired, ValueError) as exc:
            out, why = {}, str(exc)
        out = out or {"status": "NO_RESULT", "note": f"agy run gave no result ({why})"}
        if not out.get("run_dir"):
            new_runs = [rd for rd in agy_key_runs(rec["key"]) if rd not in before]
            if new_runs:
                out["run_dir"] = str(new_runs[-1])
        if agy_task_stopped(task):
            if out.get("run_dir") and out["run_dir"] not in runs:
                runs.append(out["run_dir"])
            if runs:
                agy_task_update(task, runs=runs)
            return {"status": "ENDED", "note": "stopped by the operator", "run_dir": out.get("run_dir", "")}
        if out["status"] not in ("SUCCESS", "ENDED", "NO_ANSWER"):
            out = agy_recover_final(out)
        if out["status"] == "NO_RESULT" and out.get("run_dir"):
            agy_stop_abandoned_run(out["run_dir"], out.get("note") or "agy run exited without a result")
        if out.get("run_dir") and out["run_dir"] not in runs:
            runs.append(out["run_dir"])
        pin_fields = {}
        if not rec.get("model") and out.get("run_dir"):
            obs = agy_non_plan_model(agy_run_observed_model(out["run_dir"]))
            if obs and obs != "default":
                rec["model"] = obs
                pin_fields["model"] = obs
                if rec.get("agy_model") in ("", "default"):
                    rec["agy_model"] = obs
                    pin_fields["agy_model"] = obs
        agy_task_update(task, runs=runs, last_status=out["status"], **pin_fields)
        return out

    cid = rec.get("conversation", "")  # `agy task --continues`: the earlier task's conversation
    out = one(prompt, cid)
    if agy_task_stopped(task):
        return
    if out["status"] not in ("SUCCESS", "ENDED", "NO_ANSWER"):
        out = agy_recover_final(out)
    if out["status"] not in ("SUCCESS", "ENDED", "NO_ANSWER"):  # hung, crashed, stalled, timed out or no result: once more
        if agy_task_stopped(task):
            return
        agy_retire_abandoned_run(rec["key"], out.get("run_dir"), out["status"])
        retry_prompt, retry_cid, carried = agy_prepare_retry(task, prompt, cid, out)
        agy_task_update(task, retries=1, first_status=out["status"],
                        retry_resumed=bool(retry_cid and retry_cid != cid),
                        carried_followups=len(carried))
        track_update(task, agy_retries=1)
        out = one(retry_prompt, retry_cid)
        if agy_task_stopped(task):
            return
    added = AGY_TASKS / f"{task}.add.md"
    while True:
        with lock():  # `agy add` checks the state under this lock, so added work is sent or reported, never lost
            path = AGY_TASKS / f"{task}.json"
            rec = load(path) or rec
            if rec.get("status") == "STOPPED":
                return  # preserve operator STOPPED state; never overwrite with FAILED/CRASHED or self-heal
            more = read(added).strip() if out["status"] == "SUCCESS" and added.exists() else ""
            if more:
                added.unlink()
            else:
                state = {"SUCCESS": "done", "ENDED": "ended"}.get(out["status"], "failed")
                rec.update(state=state, status=out["status"], note=out.get("note", ""), finished=time.time(),
                           final_state=out.get("final_state", ""), final_report=out.get("final_report", False),
                           response=out.get("response", ""), conversation_id=out.get("conversation_id", ""),
                           last_event=out.get("last_event", ""), window=out.get("window", ""),
                           run_dir=out.get("run_dir", ""), unsent=read(added).strip() if added.exists() else "")
                save(path, rec)
                break
        out = one(more, out.get("conversation_id", "")) if out.get("conversation_id") else one(f"{prompt}\n\n{more}")
    track_update(task, **({"done": time.time()} if state == "done" else {"failed": True} if state == "failed"
                          else {"ended": True}))
    for i in items():  # what agy waited on is settled when its task ends
        if i["worker"] == rec.get("key") and i.get("state") == "open":
            update_item(i["id"], state="closed", note=f"agy's task ended ({state})")
    try:  # deterministic post-task performance/error evaluation & bounded self-healing (fresh code if upgraded)
        ev = _agy_supervise_eval(task, rec, me_src, code_mtime)
        rec = load(AGY_TASKS / f"{task}.json") or rec
        if ev and not rec.get("eval"):
            rec["eval"] = ev
    except Exception as exc:
        daemon_log(f"agy eval/self-heal failed for task {task}: {exc}")
    if state == "done":  # the Results tab, as a worker's own hook records its DONE
        eng = engine_name()
        res_summary = (brief(rec["response"], 180) if eng == "agy" else
                       f"agy's own answer, not checked by a Claude worker: {brief(rec['response'], 160)}")
        ver_note = ("Completed by agy." if eng == "agy" else
                    "Not checked: agy's own answer; no Claude worker checked it.")
        mark = f"{COLORS[rec['color']][1]} " if rec.get("color") in COLORS else ""
        record_result({"key": f"done:agy:{task}", "kind": "DONE", "worker": "agy", "mark": mark, "task": task,
                       "title": rec.get("title", ""), "result": res_summary, "verified": ver_note,
                       "report": agy_task_words(rec)})
    with lock():
        emit("AGY", {"id": task, "worker": "agy", "kind": state.upper()}, f"({rec.get('title', '')})")
    daemon_log(f"agy {task_ref(task, rec.get('title', ''))}: {state.upper()} ({out['status']})")
    if rec.get("repo") and rec.get("worktree"):
        try:
            pruned = agy_prune_stale_worktrees(rec["repo"])
            if pruned:
                daemon_log(f"pruned stale worktree(s) after task {task}: {', '.join(pruned)}")
        except Exception:
            pass


def cmd_agy_report(a):
    """The result of an agy task the router ran, for the router to tell the operator; it counts as told."""
    rec = load(AGY_TASKS / f"{a.task}.json")
    if not rec:
        sys.exit(f"no agy task {a.task}")
    if rec.get("state") == "running":
        runs = agy_key_runs(rec.get("key", ""))
        print(f"RUNNING agy {task_ref(a.task, rec.get('title', ''))}: agy is still working on it, since "
              f"{est(rec['started'], '%H:%M %Z')}" + (f". Run folder: {runs[-1]}" if runs else "")
              + f". The watch prints `AGY {a.task} agy ...` when it ends.")
        return
    print(agy_task_words(rec))
    label = {"done": "## ✅ DONE", "failed": "## ❌ FAILED", "ended": "## ⚪ STATUS"}[rec["state"]]
    style = ("in the plain-English 5-part format (`You asked:` -> `🟢🟢 **verdict** 🟢🟢` -> 3-5 short flat bullets "
             "with bold lead-ins -> brief closing line; no ### headings, no tables, no unasked jargon)")
    if rec["state"] == "ended":
        if engine_name() == "agy":
            print(f"\nTELL the operator now, under {label}: one plain line that agy's console was closed before finishing "
                  "and the run folder. Do not start it again unless the operator asks. Text it if away and texts are on.")
        else:
            print(f"\nTELL the operator now, under {label}: one plain line that agy's console was closed before finishing, "
                  "saying plainly that no Claude worker checked it, and the run folder. Do not start it again unless the "
                  "operator asks. Text it if away.")
    elif engine_name() == "agy":
        print(f"\nTELL the operator now, under {label}: relay the result above {style}, noting the run folder in the "
              "closing line. Text it if away and texts are on.")
    else:
        print(f"\nTELL the operator now, under {label}: relay the result above {style}, noting in the closing line that "
              "it is agy's own answer and that no Claude worker checked it, with the run folder. Text it if away.")
    if not rec.get("reported"):
        agy_task_update(a.task, reported=time.time())


# ---- deterministic post-task evaluation, self-learning, and bounded self-healing ----

AGY_HUNG_IDLE_RE = re.compile(r"nothing to its log for (\d+)\s*s\s*\(limit\s*(\d+)\s*s\)")
AGY_TRUNC_MARK = "The tool's output was truncated due to being too long"
AGY_STEP_OUT_RE = re.compile(r"\.system_generated/steps/\d+/output\.txt")
AGY_EXIT_CODE_RE = re.compile(r"Command exited with code (\d+)")
# anchor hook denial / step error / truncated exit-code checks to the start of a GENERIC step body
# (after agy's Created At / Completed At headers) so reading source code, diffs, or logs never false-positives.
AGY_HOOK_DENIAL_RE = re.compile(
    r"^(?:(?:Encountered error in (?:step|tool) execution:\s*)?"
    r"(?:tool call denied by pre-tool hook|blocked by hook|denied by hook|pretooluse hook denied|held back\b)"
    r"|\{\s*\"decision\"\s*:\s*\"deny\")",
    re.I,
)
AGY_STEP_ERR_RE = re.compile(r"^Encountered error in (?:step|tool) execution:", re.I)
AGY_TRUNC_EXIT_RE = re.compile(r"^Here is a preview[^\n]*:\nCommand exited with code (\d+)", re.M)
# detect silent API/KQL errors (HTTP 400/403 probe failures, KQL SyntaxError/SemanticError/BadArgumentError)
# printed inside exit-0 run_command outputs, while skipping source/diff/test/forensic log-inspection commands.
AGY_SILENT_SKIP_CMD_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:git\s+(?:diff|show|log|status)|grep|rg|ag|sed|awk|head|tail|cat|less)\b"
    r"|\b(?:selftest|pytest|unittest|agy\s+finish)\b|final-report\.md|events\.jsonl|transcript\.txt|agy-runs/",
    re.I,
)
AGY_KQL_ERR_RE = re.compile(
    r'"code"\s*:\s*"(?:BadArgumentError|SyntaxError|SemanticError|SYN\d{4}|SEM\d{4})"'
    r'|\b(?:SYN\d{4}|SEM\d{4})\b[^\n]{0,120}(?:SyntaxError|SemanticError|could not be parsed|Failed to resolve)',
    re.I,
)
AGY_API_JSON_ERR_RE = re.compile(
    r'"error"\s*:\s*\{\s*"code"\s*:\s*"(?:Forbidden|ErrorAccessDenied|Authorization_RequestDenied|BadRequest|AuthenticationError|InvalidAuthenticationToken|Request_BadRequest)"'
    r'|"error"\s*:\s*\{[^}\n]{0,240}"message"\s*:\s*"[^"\n]{0,240}(?:not valid|not allowed|Missing scope|Insufficient permissions|Access is denied|Resource not found|AADSTS\d+|not found in the tenant)',
    re.I,
)
AGY_HTTP_4XX_RE = re.compile(
    r'(?:\(HTTP\s*(?:400|403)\)|\bHTTP\s+(?:400|403)\b|\b(?:400\s+Bad\s+Request|403\s+Forbidden)\b|\((?:400|403),\s*[\'"]\s*\{\s*"error")',
    re.I,
)
AGY_CODE_LINE_RE = re.compile(r"^(?:\s*\d+:|[\+\-]|@@)")
# turn-by-turn redundant read-only re-check patterns (catch repeated read-only checks without
# an intervening state change to that system, while permitting legitimate read-before-write + read-after-write pairs).
AGY_DOC_PATH_RE = re.compile(
    r"(?:\.(?:md|docx|txt|pdf|csv|html)$|/agy-runs/|final-report\.|Documents/[^/]+/[^/]+/plan\.json$)",
    re.I,
)
AGY_TICKET_CLI_RE = re.compile(
    r"(?:^|[\s/])(?:jira|linear)\s+(status|list|view|get|close|comment|update|create)\b"
    r"(?:\s+([^\s;|&'\"]+))?",
    re.I,
)
# match only real script executions (interpreter + non-(-m/-c) flags + script, or direct path-qualified
# executable at command position), never filename/glob operands passed to grep, git diff, cat, ls, or py_compile.
_AGY_SCRIPT_INTERP_RE = (
    r'(?:"[^"\n]*?(?:python3?(?:\.\d+)?(?:\.exe)?|py(?:\.exe)?|bash|sh|zsh|dash|pwsh(?:\.exe)?|powershell(?:\.exe)?)"'
    r"|'[^'\n]*?(?:python3?(?:\.\d+)?(?:\.exe)?|py(?:\.exe)?|bash|sh|zsh|dash|pwsh(?:\.exe)?|powershell(?:\.exe)?)'"
    r'|(?:\S*[\\/])?(?:python3?(?:\.\d+)?(?:\.exe)?|py(?:\.exe)?|bash|sh|zsh|dash|pwsh(?:\.exe)?|powershell(?:\.exe)?|source|\.)'
    r'|["\']?\$[A-Za-z_][A-Za-z0-9_]*["\']?)'
)
_AGY_SCRIPT_PREFIX_RE = (
    r'(?:^(?:\(\s*)?|[;&|{\n]\s*|\$\(\s*|\b(?:then|do|else)\s+)'
    r'(?:[A-Za-z_][A-Za-z0-9_]*=\S+\s+)*'
    r'(?:(?:env|sudo|nohup|time|command|exec|&)\s+)*'
)
_AGY_SCRIPT_FLAGS_RE = (
    r'(?:\s+-(?![mc]\b)[A-Za-z0-9-]+(?:\s+(?:Bypass|Unrestricted|RemoteSigned|AllSigned|Default))?)*'
)
_AGY_SCRIPT_ARG_RE = (
    r'(?:"([^"\n*?\[\]]+\.(?:py|sh|ps1))"'
    r"|'([^'\n*?\[\]]+\.(?:py|sh|ps1))'"
    r'|([^\s"\'*?\[\];&|()]+\.(?:py|sh|ps1)))'
)
_AGY_SCRIPT_DIRECT_RE = (
    r'(?:"([^"\n*?\[\]]*[\\/][^"\n*?\[\]]+\.(?:py|sh|ps1))"'
    r"|'([^'\n*?\[\]]*[\\/][^'\n*?\[\]]+\.(?:py|sh|ps1))'"
    r'|([^\s"\'*?\[\];&|()]*[\\/][^\s"\'*?\[\];&|()]+\.(?:py|sh|ps1)))'
)
AGY_SCRIPT_CALL_RE = re.compile(
    _AGY_SCRIPT_PREFIX_RE + r'(?:' + _AGY_SCRIPT_INTERP_RE + _AGY_SCRIPT_FLAGS_RE + r'\s+' + _AGY_SCRIPT_ARG_RE
    + r'|' + _AGY_SCRIPT_DIRECT_RE + r')(?=["\'\s;&|()]|$)',
    re.I,
)
AGY_REMOTE_SCRIPT_HINT_RE = re.compile(
    r"(?:\.claude/skills/|claude-tools/|api|cloud|deploy|remote|sync|audit|auth|sign|fetch|query)",
    re.I,
)
_AGY_GIT_ARG_RE = r'(?:"[^"\n]+"|\'[^\'\n]+\'|\S+)'
_AGY_GIT_OPTS_RE = (
    r'(?:(?:-C|-c|--git-dir|--work-tree)\s+' + _AGY_GIT_ARG_RE + r'\s+'
    r'|(?:--git-dir|--work-tree)=' + _AGY_GIT_ARG_RE + r'\s+'
    r'|(?:--no-pager|-P)\s+)*'
)
AGY_GIT_PUSH_RE = re.compile(r"\bgit\s+" + _AGY_GIT_OPTS_RE + r"push\b", re.I)
AGY_REMOTE_WRITE_RE = re.compile(
    r"(?:(?<!\S)--(?:apply|delete|remove|release|block|unblock|close|enable|disable|remediate|create|update|set|assign|reset|revoke|purge)\b"
    r"|(?<!\S)-X\s*(?:POST|PATCH|PUT|DELETE)\b"
    r"|method\s*=\s*['\"](?:POST|PATCH|PUT|DELETE)['\"]"
    r"|\brequests\.(?:post|patch|put|delete)\s*\("
    r"|\b(?:az|gh|cf)\s+[^\n]*\b(?:create|update|delete|set|assign|close|merge|deploy|put|start|stop|restart|purge|edit|comment|release)\b"
    r"|\b(?:wrangler|npm\s+run)\s+(?:deploy|publish)\b"
    r"|\bgit\s+" + _AGY_GIT_OPTS_RE + r"push\b"
    r"|\bssh\b[^\n]*(?:\b(?:set|delete|remove|add|restart|reload|systemctl|iptables|rm|mv|cp|tee|sed\s+-i|wg\s+set)\b|command=set\b))",
    re.I,
)
AGY_READONLY_POST_RE = re.compile(r"(?:/query\b|/runHuntingQuery\b|command=get\b|networkConfigImpact\b)", re.I)
AGY_HARD_REMOTE_WRITE_RE = re.compile(
    r"(?:(?<!\S)--(?:apply|delete|remove|release|block|unblock|close|enable|disable|remediate|set|assign|reset|revoke|purge)\b"
    r"|(?<!\S)-X\s*(?:PATCH|PUT|DELETE)\b"
    r"|method\s*=\s*['\"](?:PATCH|PUT|DELETE)['\"]"
    r"|\brequests\.(?:patch|put|delete)\s*\("
    r"|\b(?:az|gh|cf)\s+[^\n]*\b(?:create|update|delete|set|assign|close|merge|deploy|put|start|stop|restart|purge|edit|comment|release)\b"
    r"|\b(?:wrangler|npm\s+run)\s+(?:deploy|publish)\b"
    r"|\bgit\s+" + _AGY_GIT_OPTS_RE + r"push\b)",
    re.I,
)
AGY_LOCAL_WRITE_RE = re.compile(
    r"(?:\bgit\s+" + _AGY_GIT_OPTS_RE + r"(?:add|commit|merge|rebase|checkout|switch|reset|cherry-pick|stash|pull|revert|restore|worktree\s+(?:add|remove|prune|move|lock|unlock|repair)|branch\s+-[dDmM])\b"
    r"|\brouterctl(?:\.py)?\s+(?:install|setup|scan|close|mark|agy\s+(?:stop|add|task))\b"
    r"|\b(?:rm|mv|cp|mkdir|chmod|ln|pkill|killall)\s+|\bkill\s+(?:-[A-Za-z0-9]+\s+)*\d+\b"
    r"|\b(?:pip|npm)\s+install\b|\bnpm\s+run\s+build\b|\bsed\s+-i\b|shutil\.copy)",
    re.I,
)
AGY_DOC_WRITE_RE = re.compile(r"\bmd_to_docx\.py\b", re.I)
AGY_CLI_READ_RE = re.compile(
    r"(?:^|[;&|]\s*)(?:"
    r"(?:python3?\s+)?(?:\./)?(?:[^\s]*?/)?routerctl(?:\.py)?\s+(?:doctor|selftest|status|queue|projects|learnings|track|eval)\b[^\n;&|]*"
    r"|(?:python3?(?:\.\d+)?|py)\s+-m\s+py_compile\b[^\n;&|]*"
    r"|git\s+" + _AGY_GIT_OPTS_RE + r"(?:status|diff|log|branch|worktree\s+list|rev-parse)\b[^\n;&|]*"
    r"|(?:az|gh|cf)\s+[^\n;&|]*\b(?:list|show|view|status|get)\b[^\n;&|]*"
    r"|(?:pytest|npm\s+test)\b[^\n;&|]*"
    r")",
    re.I,
)
AGY_TRIVIAL_CMD_RE = re.compile(r"^(?:echo\b|pwd\b|true\b|false\b|cd\b|ls\b|cat\s+<<|cat\s+>|set\s+-[a-z]+)", re.I)
AGY_REMOTE_CMD_HINT_RE = re.compile(
    r"(?:https?://|\bssh\b|\bcurl\b|\baz\b|\bgh\b|\baws\b|\bgcloud\b|\bcf\b)",
    re.I,
)


def _agy_split_cmd_segments(cmdline):
    """Split a shell command into ordered segments, keeping POSIX heredocs and PowerShell here-strings intact."""
    lines = str(cmdline or "").splitlines()
    segs = []
    i = 0
    while i < len(lines):
        ln = lines[i]
        m_pw = AGY_PWSH_HEREDOC_START_RE.match(ln)
        if m_pw:
            close_tok = m_pw.group(2) + "@"
            buf = [ln]
            i += 1
            while i < len(lines):
                cur = lines[i]
                buf.append(cur)
                if cur.startswith(close_tok) and (len(cur) == 2 or cur[2].isspace() or cur[2] in "|;&>"):
                    i += 1
                    break
                i += 1
            segs.append("\n".join(buf))
            continue
        m_hd = re.search(r"<<-?\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)['\"]?", ln)
        if m_hd:
            delim = m_hd.group(1)
            buf = [ln]
            i += 1
            while i < len(lines):
                buf.append(lines[i])
                if lines[i].strip() == delim:
                    i += 1
                    break
                i += 1
            segs.append("\n".join(buf))
        else:
            segs.append(ln)
            i += 1
    return segs


def _agy_segment_shell_text(seg):
    """Return only the outer shell command line(s) for a segment, excluding inline heredoc/here-string bodies.
    Prevents shell script/CLI regexes from matching string literals inside inline Python/data blocks."""
    if "\n" not in seg:
        return seg
    lines = seg.splitlines()
    first = lines[0]
    m_pw = AGY_PWSH_HEREDOC_START_RE.match(first)
    if m_pw:
        close_tok = m_pw.group(2) + "@"
        last = lines[-1]
        return last[2:].strip() if last.startswith(close_tok) else ""
    if re.search(r"<<-?\s*['\"]?[A-Za-z_][A-Za-z0-9_]*['\"]?", first):
        return first
    return seg


def _agy_detect_redundant_rechecks(actions):
    """Inspect ordered tool actions and flag repeated read-only checks with no intervening state change
    in that scope (remote, local), while allowing read-before-write + read-after-write verification pairs."""
    seen = {}  # (scope, key) -> first_turn
    rechecks = []
    for act in actions:
        if act.get("failed"):
            continue
        name = act.get("name") or ""
        args = act.get("args") if isinstance(act.get("args"), dict) else {}
        turn = int(act.get("turn") or 0)
        if name in ("write_file", "edit_file", "replace_file_content", "multi_replace_file_content", "write_to_file"):
            p = str(args.get("Path") or args.get("path") or args.get("TargetFile") or "")
            if not AGY_DOC_PATH_RE.search(p):
                for k in list(seen):
                    if k[0] == "local":
                        del seen[k]
            else:
                # editing a scratch script inside /agy-runs/ (e.g. build_macos_router.py) modifies that
                # exact script without clearing unrelated repo checks (git status, selftest, py_compile).
                base = Path(p.replace("\\", "/")).name.lower()
                if base.endswith((".py", ".sh", ".ps1")):
                    pref = f"script:{base}"
                    for k in list(seen):
                        if k[0] == "local" and (k[1] == pref or k[1].startswith(pref + ":")):
                            del seen[k]
            continue
        if name != "run_command":
            continue
        cmdline = str(args.get("CommandLine") or "")
        if "agy finish" in cmdline or "final-report.md" in cmdline:
            continue
        turn_added = set()
        any_write = False
        extracted_any = False
        for seg in _agy_split_cmd_segments(cmdline):
            s = seg.strip()
            if not s or s.startswith("#"):
                continue
            t_matches = list(AGY_TICKET_CLI_RE.finditer(s))
            t_wrote = any(tm.group(1).lower() in ("close", "comment", "update", "create") for tm in t_matches)
            if t_wrote:
                any_write = True
                for k in list(seen):
                    if k[0] == "remote":
                        del seen[k]
            is_rem_write = bool(AGY_REMOTE_WRITE_RE.search(s)) and not (
                AGY_READONLY_POST_RE.search(s) and not AGY_HARD_REMOTE_WRITE_RE.search(s)
            )
            if is_rem_write:
                any_write = True
                is_git_push = bool(AGY_GIT_PUSH_RE.search(s))
                for k in list(seen):
                    if k[0] == "remote" or (is_git_push and k[0] == "local" and k[1].lower().startswith("cli:git ")):
                        del seen[k]
            is_loc_write = bool(AGY_LOCAL_WRITE_RE.search(s))
            if is_loc_write:
                any_write = True
                for k in list(seen):
                    if k[0] == "local":
                        del seen[k]
            is_doc_write = bool(AGY_DOC_WRITE_RE.search(s))
            if is_doc_write:
                any_write = True
            keys_found = []
            for tm in t_matches:
                sub = tm.group(1).lower()
                if sub in ("list", "status", "view", "get"):
                    keys_found.append(("remote", f"ticket_cli:{sub}:{(tm.group(2) or '').strip()}"))
            shell_s = _agy_segment_shell_text(s)
            if not is_rem_write and not is_doc_write and shell_s:
                for sm in AGY_SCRIPT_CALL_RE.finditer(shell_s):
                    sp = next((g for g in sm.groups() if g), "")
                    if not sp:
                        continue
                    base = Path(sp.replace("\\", "/")).name.lower()
                    if base in ("routerctl.py", "md_to_docx.py", "check_text.py"):
                        continue
                    scope = "remote" if AGY_REMOTE_SCRIPT_HINT_RE.search(sp) else "local"
                    if scope == "local" and is_loc_write:
                        continue
                    # Include meaningful script args (excluding pipes, redirects, subshell ), 2>&1, || true) so different targets stay distinct
                    tail_line = shell_s[sm.end():].splitlines()[0] if shell_s[sm.end():] else ""
                    tail_line = re.split(r"(?:\||&&|;|\)|2>&1|>\s|\|\|\s*true)", tail_line, maxsplit=1)[0]
                    tail_clean = re.sub(r"\s+", " ", tail_line.strip(" \"'")).strip()
                    key = f"script:{base}" + (f":{tail_clean[:50]}" if tail_clean else "")
                    keys_found.append((scope, key))
            if not is_loc_write and not is_rem_write and not is_doc_write and shell_s:
                for cm in AGY_CLI_READ_RE.finditer(shell_s):
                    raw_c = re.sub(r"\s+", " ", cm.group(0).strip().lstrip(";&|").strip())
                    raw_c = re.sub(r"\s*(?:2>&1|\|\|\s*true|>[^\s;&|]+)\s*$", "", raw_c).strip()
                    scope = "remote" if re.match(r"^(?:az|gh|cf)\b", raw_c, re.I) else "local"
                    keys_found.append((scope, f"cli:{raw_c[:90]}"))
            if keys_found:
                extracted_any = True
            for sk in keys_found:
                if sk in turn_added:
                    continue
                if sk in seen and seen[sk] < turn:
                    rechecks.append({"turn": turn, "prev_turn": seen[sk], "scope": sk[0], "key": sk[1]})
                else:
                    seen[sk] = turn
                turn_added.add(sk)
        # Fallback for exact-duplicate read-only commands/queries across turns (when no finer key matched)
        if not any_write and not extracted_any:
            norm = re.sub(r"\s+", " ", cmdline.strip())
            norm = re.sub(r"\s*(?:2>&1|\|\|\s*true)\s*$", "", norm).strip()
            if len(norm) >= 16 and not AGY_TRIVIAL_CMD_RE.match(norm):
                scope = "remote" if AGY_REMOTE_CMD_HINT_RE.search(norm) else "local"
                cmd_hash = hashlib.sha1(norm.encode("utf-8", errors="replace")).hexdigest()[:12]
                sk = (scope, f"cmd:{cmd_hash}")
                if sk in seen and seen[sk] < turn:
                    rechecks.append({"turn": turn, "prev_turn": seen[sk], "scope": scope, "key": f"cmd:{norm[:60]}"})
                else:
                    seen[sk] = turn
    return rechecks


def _agy_generic_body(content):
    """Strip agy's leading Created At / Completed At timestamp header lines from a GENERIC step's content."""
    lines = str(content or "").splitlines()
    i = 0
    while i < len(lines) and (lines[i].startswith("Created At:") or lines[i].startswith("Completed At:")):
        i += 1
    return "\n".join(lines[i:]).lstrip()
AGY_PURE_FINISH_CMD_RE = re.compile(
    r"""^(?:&\s+)?(?:["']?(?:\S*[\\/])?(?:python3?(?:\.\d+)?(?:\.exe)?|py(?:\.exe)?)["']?\s+)?["']?(?:\S*[\\/])?routerctl(?:\.py)?["']?\s+agy\s+finish\b""",
    re.I,
)
AGY_FINISH_CMD_SUBSTR_RE = re.compile(r"""\bagy\s+finish\b|['"]agy['"]\s*,\s*['"]finish['"]""", re.I)
AGY_SHELL_ASSIGN_RE = re.compile(
    r"""^(?:[A-Za-z_][A-Za-z0-9_]*=|\$[A-Za-z_][A-Za-z0-9_]*\s*=\s*(?:["'](?:[^"'`$\r\n]|\$env:[A-Za-z_][A-Za-z0-9_]*|\$\{env:[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Za-z_][A-Za-z0-9_]*)*["']|\$env:[A-Za-z_][A-Za-z0-9_]*|\$\{env:[A-Za-z_][A-Za-z0-9_]*\})\s*$)"""
)
AGY_HEREDOC_REPORT_RE = re.compile(
    r"""^\s*(?:cat|tee)\b.*final-report\.md.*<<-?\s*['"]?([A-Za-z0-9_]+)['"]?\s*$"""
    r"""|^\s*(?:cat|tee)\b.*<<-?\s*['"]?([A-Za-z0-9_]+)['"]?\s*>\s*.*final-report\.md["']?\s*$""",
    re.I,
)
AGY_PWSH_HEREDOC_START_RE = re.compile(r"""^\s*(?:(\$[A-Za-z_][A-Za-z0-9_]*)\s*=\s*)?@(['"])\s*$""")
AGY_PWSH_PIPE_REPORT_RE = re.compile(r"""^\|\s*(?:Set-Content|Out-File)\b.*final-report\.md\b""", re.I)
AGY_PWSH_WRITE_REPORT_RE = re.compile(r"""^(?:Set-Content|Out-File)\b.*final-report\.md\b""", re.I)
AGY_PWSH_ASSIGN_LHS_RE = re.compile(r"""^\$([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$""")
AGY_PWSH_SAFE_VAL_RE = re.compile(
    r"""^(?:"(?:[^"`$\r\n]|`[nrt0`]|\$env:[A-Za-z_][A-Za-z0-9_]*|\$\{env:[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Za-z_][A-Za-z0-9_]*)*"|'[^'\r\n]*'"""
    r"""|\$env:[A-Za-z_][A-Za-z0-9_]*|\$\{env:[A-Za-z_][A-Za-z0-9_]*\}|\$[A-Za-z_][A-Za-z0-9_]*"""
    r"""|[A-Za-z0-9_.:\\/+-]+)$"""
)
AGY_PWSH_ENV_NEWLINE_RE = re.compile(r"""^\[(?:System\.)?Environment\]::NewLine$""", re.I)
AGY_PWSH_PATH_COMBINE_RE = re.compile(r"""^\[(?:System\.)?IO\.Path\]::Combine\(\s*(.+)\s*\)$""", re.I)
AGY_PWSH_WRITEALLTEXT_RE = re.compile(r"""^\[(?:System\.)?IO\.File\]::WriteAllText\(\s*(.+)\s*\)$""", re.I)
AGY_PWSH_SAFE_ENC_RE = re.compile(
    r"""^(?:\[(?:System\.)?Text\.Encoding\]::[A-Za-z0-9_]+"""
    r"""|\[(?:System\.)?Text\.UTF8Encoding\]::new\(\s*(?:\$(?:true|false))?\s*\)"""
    r"""|New-Object\s+(?:-TypeName\s+)?(?:System\.)?Text\.UTF8Encoding(?:\s*\(\s*(?:\$(?:true|false))?\s*\)|\s+(?:-ArgumentList\s+)?\$(?:true|false))?"""
    r"""|\$[A-Za-z_][A-Za-z0-9_]*)$""",
    re.I,
)
_AGY_PWSH_WRITE_VAL_FLAGS = frozenset({
    "-path", "-literalpath", "-filepath", "-value", "-inputobject",
    "-encoding", "-stream", "-delimiter", "-width",
})
_AGY_PWSH_WRITE_PATH_FLAGS = frozenset({"-path", "-literalpath", "-filepath"})
_AGY_PWSH_WRITE_TEXT_FLAGS = frozenset({"-value", "-inputobject"})
_AGY_PWSH_WRITE_SWITCH_FLAGS = frozenset({"-nonewline", "-force", "-append", "-noclobber", "-passthru"})
AGY_PWSH_PIPE_PYTHON_RE = re.compile(
    r"""^\|\s*(?:&\s+)?["']?(?:\S*[\\/])?(?:python3?(?:\.\d+)?(?:\.exe)?|py(?:\.exe)?)["']?(?:\s+-[A-Za-z0-9]+)*\s+-\s*$""",
    re.I,
)
AGY_BASH_PY_HEREDOC_RE = re.compile(
    r"""^\s*(?:["']?(?:\S*[\\/])?python3?(?:\.\d+)?(?:\.exe)?["']?\s+)-\s*<<-?\s*['"]?([A-Za-z0-9_]+)['"]?\s*$""",
    re.I,
)
_AGY_PURE_FIN_IMPORTS = frozenset({"os", "pathlib", "subprocess", "sys"})
_AGY_PURE_FIN_BUILTINS = frozenset({"str", "len", "bool", "int", "repr", "print", "SystemExit"})
_AGY_PURE_FIN_ALLOWED_QUALS = frozenset({
    "pathlib.Path", "os.path.join", "os.path.expanduser", "os.path.abspath",
    "os.environ.get", "os.getenv", "sys.exit", "sys.stdout.write", "sys.stderr.write",
})
_AGY_PURE_FIN_SUBPROC_QUALS = frozenset({
    "subprocess.run", "subprocess.check_call", "subprocess.call", "subprocess.check_output",
})
_AGY_PURE_FIN_SAFE_METHODS = frozenset({
    "strip", "lstrip", "rstrip", "encode", "decode", "splitlines", "format", "replace",
    "startswith", "endswith", "lower", "upper", "join", "check_returncode",
})
_AGY_PURE_FIN_DISALLOWED_NODES = (
    ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda,
    ast.For, ast.AsyncFor, ast.While, ast.Delete, ast.Global, ast.Nonlocal,
    ast.Await, ast.Yield, ast.YieldFrom,
)


def _agy_is_pure_finish_python(code):
    """AST-verify that inline Python ONLY writes final-report.md and invokes `routerctl agy finish`."""
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False
    if not tree.body:
        return False
    for node in ast.walk(tree):
        if isinstance(node, _AGY_PURE_FIN_DISALLOWED_NODES):
            return False
    imported = {}
    report_vars = set()
    open_report_vars = set()
    var_exprs = {}
    saw_finish = False

    def _qual(node):
        if isinstance(node, ast.Name):
            return imported.get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            base = _qual(node.value)
            return f"{base}.{node.attr}" if base else None
        return None

    def _is_report_path(expr, seen=frozenset()):
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            return expr.value.strip().lower().endswith("final-report.md")
        if isinstance(expr, ast.Name):
            if expr.id in report_vars:
                return True
            if expr.id in var_exprs and expr.id not in seen:
                return _is_report_path(var_exprs[expr.id], seen | {expr.id})
            return False
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
            return _is_report_path(expr.right, seen)
        if isinstance(expr, ast.JoinedStr) and expr.values:
            last = expr.values[-1]
            return isinstance(last, ast.Constant) and isinstance(last.value, str) and last.value.strip().lower().endswith("final-report.md")
        if isinstance(expr, ast.Call):
            q = _qual(expr.func)
            if q in ("pathlib.Path", "os.path.join", "str") and expr.args:
                return _is_report_path(expr.args[-1], seen)
        return False

    def _is_routerctl_arg(expr, seen=frozenset()):
        if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
            tail = re.split(r"[\\/]", expr.value.strip().strip("'\""))[-1].lower()
            return tail in ("routerctl", "routerctl.py")
        if isinstance(expr, ast.Name) and expr.id in var_exprs and expr.id not in seen:
            return _is_routerctl_arg(var_exprs[expr.id], seen | {expr.id})
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Div):
            return _is_routerctl_arg(expr.right, seen)
        if isinstance(expr, ast.JoinedStr) and expr.values:
            last = expr.values[-1]
            if isinstance(last, ast.Constant) and isinstance(last.value, str):
                tail = re.split(r"[\\/]", last.value.strip().strip("'\""))[-1].lower()
                return tail in ("routerctl", "routerctl.py")
        if isinstance(expr, ast.Call):
            q = _qual(expr.func)
            if q in ("pathlib.Path", "os.path.join", "str") and expr.args:
                return _is_routerctl_arg(expr.args[-1], seen)
        return False

    def _is_finish_subproc(call):
        shell_val = False
        for kw in call.keywords:
            if kw.arg == "executable":
                return False
            if kw.arg == "shell":
                if not (isinstance(kw.value, ast.Constant) and kw.value.value is False):
                    shell_val = True
        if not call.args:
            return False
        arg0 = call.args[0]
        if isinstance(arg0, ast.Name) and arg0.id in var_exprs:
            arg0 = var_exprs[arg0.id]
        if shell_val:
            return isinstance(arg0, ast.Constant) and isinstance(arg0.value, str) and bool(AGY_PURE_FINISH_CMD_RE.match(arg0.value.strip()))
        if not isinstance(arg0, (ast.List, ast.Tuple)) or len(arg0.elts) < 3:
            return False
        rc_idx = next((idx for idx, el in enumerate(arg0.elts) if _is_routerctl_arg(el)), -1)
        if rc_idx < 0:
            return False
        for idx in range(rc_idx + 1, len(arg0.elts) - 1):
            a, b = arg0.elts[idx], arg0.elts[idx + 1]
            if (isinstance(a, ast.Constant) and isinstance(a.value, str) and a.value.lower() == "agy"
                    and isinstance(b, ast.Constant) and isinstance(b.value, str) and b.value.lower() == "finish"):
                return True
        return False

    def _is_report_open(call):
        if _qual(call.func) != "open" or not call.args or not _is_report_path(call.args[0]):
            return False
        mode_node = call.args[1] if len(call.args) >= 2 else next((kw.value for kw in call.keywords if kw.arg == "mode"), None)
        if mode_node is None:
            return False
        return isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str) and mode_node.value in ("w", "wb", "wt")

    def _check_expr(expr):
        nonlocal saw_finish
        if expr is None:
            return True
        if isinstance(expr, ast.Call):
            for a in expr.args:
                if not _check_expr(a):
                    return False
            for kw in expr.keywords:
                if not _check_expr(kw.value):
                    return False
            q = _qual(expr.func)
            if q in _AGY_PURE_FIN_SUBPROC_QUALS:
                if not _is_finish_subproc(expr):
                    return False
                saw_finish = True
                return True
            if q in _AGY_PURE_FIN_ALLOWED_QUALS or q in _AGY_PURE_FIN_BUILTINS:
                return True
            if q == "open":
                return _is_report_open(expr)
            if isinstance(expr.func, ast.Attribute):
                if not _check_expr(expr.func.value):
                    return False
                attr = expr.func.attr
                if attr in ("write_text", "write_bytes"):
                    return _is_report_path(expr.func.value)
                if attr in ("write", "close"):
                    return isinstance(expr.func.value, ast.Name) and expr.func.value.id in open_report_vars
                if attr in _AGY_PURE_FIN_SAFE_METHODS:
                    return True
            return False
        for child in ast.iter_child_nodes(expr):
            if not _check_expr(child):
                return False
        return True

    def _check_stmts(stmts):
        for stmt in stmts:
            if isinstance(stmt, ast.Import):
                for alias in stmt.names:
                    if alias.name not in _AGY_PURE_FIN_IMPORTS:
                        return False
                    imported[alias.asname or alias.name] = alias.name
            elif isinstance(stmt, ast.ImportFrom):
                if stmt.level != 0 or stmt.module not in _AGY_PURE_FIN_IMPORTS:
                    return False
                for alias in stmt.names:
                    if alias.name == "*":
                        return False
                    imported[alias.asname or alias.name] = f"{stmt.module}.{alias.name}"
            elif isinstance(stmt, ast.Assign):
                if not _check_expr(stmt.value):
                    return False
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        var_exprs[tgt.id] = stmt.value
                        if _is_report_path(stmt.value):
                            report_vars.add(tgt.id)
                        else:
                            report_vars.discard(tgt.id)
                        if isinstance(stmt.value, ast.Call) and _is_report_open(stmt.value):
                            open_report_vars.add(tgt.id)
            elif isinstance(stmt, ast.AnnAssign):
                if stmt.value is not None and not _check_expr(stmt.value):
                    return False
                if isinstance(stmt.target, ast.Name) and stmt.value is not None:
                    var_exprs[stmt.target.id] = stmt.value
                    if _is_report_path(stmt.value):
                        report_vars.add(stmt.target.id)
                    else:
                        report_vars.discard(stmt.target.id)
            elif isinstance(stmt, ast.Expr):
                if not _check_expr(stmt.value):
                    return False
            elif isinstance(stmt, ast.If):
                if not (_check_expr(stmt.test) and _check_stmts(stmt.body) and _check_stmts(stmt.orelse)):
                    return False
            elif isinstance(stmt, ast.With):
                added = []
                for item in stmt.items:
                    if not (isinstance(item.context_expr, ast.Call) and _check_expr(item.context_expr) and _is_report_open(item.context_expr)):
                        return False
                    if isinstance(item.optional_vars, ast.Name):
                        open_report_vars.add(item.optional_vars.id)
                        added.append(item.optional_vars.id)
                ok = _check_stmts(stmt.body)
                for nm in added:
                    open_report_vars.discard(nm)
                if not ok:
                    return False
            elif isinstance(stmt, ast.Raise):
                if stmt.exc is None or not (isinstance(stmt.exc, ast.Call) and _qual(stmt.exc.func) == "SystemExit" and _check_expr(stmt.exc)):
                    return False
            elif isinstance(stmt, ast.Assert):
                if not (_check_expr(stmt.test) and _check_expr(stmt.msg)):
                    return False
            elif isinstance(stmt, ast.Pass):
                continue
            else:
                return False
        return True

    return _check_stmts(tree.body) and saw_finish


def _agy_pwsh_has_unsafe_backtick(s):
    """Return True iff s has a backtick outside quotes or a non-trivial escape inside double quotes.
    PowerShell uses backtick inside double-quoted strings for literal escapes (e.g. `n, `r, `t), never command substitution."""
    in_q = None
    i, n = 0, len(s)
    while i < n:
        ch = s[i]
        if in_q == "'":
            if ch == "'":
                in_q = None
            i += 1
            continue
        if in_q == '"':
            if ch == "`":
                if i + 1 >= n or s[i + 1] not in ("n", "r", "t", "0", "`"):
                    return True
                i += 2
                continue
            if ch == '"':
                in_q = None
            i += 1
            continue
        if ch == "`":
            return True
        if ch in ("'", '"'):
            in_q = ch
        i += 1
    return False


def _agy_pwsh_strip_outer_parens(expr):
    """Strip balanced outer (...) wrappers that enclose the entire expression."""
    e = expr.strip()
    while e.startswith("(") and e.endswith(")"):
        depth = 0
        in_q = None
        wraps_all = True
        for idx, ch in enumerate(e):
            if in_q:
                if ch == in_q:
                    in_q = None
            elif ch in ("'", '"'):
                in_q = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0 and idx < len(e) - 1:
                    wraps_all = False
                    break
        if not wraps_all or depth != 0 or in_q:
            break
        e = e[1:-1].strip()
    return e


def _agy_pwsh_is_safe_text_expr(expr):
    """Return True iff expr is a safe PowerShell text value or simple `+` concatenation of safe text values."""
    e = expr.strip()
    if not e or "$(" in e or "|" in e or _agy_pwsh_has_unsafe_backtick(e):
        return False
    e = _agy_pwsh_strip_outer_parens(e)
    if not e:
        return False
    if AGY_PWSH_SAFE_VAL_RE.match(e) or AGY_PWSH_ENV_NEWLINE_RE.match(e):
        return True
    parts = []
    cur = []
    depth = 0
    in_q = None
    for ch in e:
        if in_q:
            cur.append(ch)
            if ch == in_q:
                in_q = None
        elif ch in ("'", '"'):
            in_q = ch
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
            cur.append(ch)
        elif ch == "+" and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if depth != 0 or in_q or not parts:
        return False
    parts.append("".join(cur).strip())
    if any(not p for p in parts):
        return False
    return all(_agy_pwsh_is_safe_text_expr(p) for p in parts)


def _agy_pwsh_tokenize(s):
    """Tokenize a simple PowerShell argument list (quotes and parens); return None on unsafe syntax."""
    if "$(" in s or "|" in s or _agy_pwsh_has_unsafe_backtick(s):
        return None
    toks = []
    i, n = 0, len(s)
    while i < n:
        while i < n and s[i].isspace():
            i += 1
        if i >= n:
            break
        ch = s[i]
        if ch in ("'", '"'):
            j = i + 1
            while j < n and s[j] != ch:
                j += 1
            if j >= n:
                return None
            toks.append(s[i:j + 1])
            i = j + 1
        elif ch == "(":
            depth = 1
            j = i + 1
            in_q = None
            while j < n and depth > 0:
                c = s[j]
                if in_q:
                    if c == in_q:
                        in_q = None
                elif c in ("'", '"'):
                    in_q = c
                elif c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                j += 1
            if depth != 0 or in_q:
                return None
            toks.append(s[i:j])
            i = j
        else:
            j = i
            while j < n and not s[j].isspace():
                if s[j] in ("'", '"', "(", ")"):
                    return None
                j += 1
            toks.append(s[i:j])
            i = j
    return toks


def _agy_pwsh_split_commas(s):
    """Split top-level comma-separated PowerShell method arguments; return None on unbalanced syntax."""
    if "$(" in s or "|" in s or _agy_pwsh_has_unsafe_backtick(s):
        return None
    parts = []
    cur = []
    depth = 0
    in_q = None
    for ch in s:
        if in_q:
            cur.append(ch)
            if ch == in_q:
                in_q = None
        elif ch in ("'", '"'):
            in_q = ch
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return None
            cur.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    if depth != 0 or in_q:
        return None
    parts.append("".join(cur).strip())
    return parts if all(parts) else None


def _agy_pwsh_strip_quotes(tok):
    t = tok.strip()
    if len(t) >= 2 and t[0] == t[-1] and t[0] in ("'", '"'):
        return t[1:-1]
    return t


def _agy_pwsh_eval_path_expr(expr):
    """Check if a PowerShell expression is a safe path/value expression; return (is_safe, is_report_path)."""
    e = expr.strip()
    if not e or "$(" in e or "|" in e or _agy_pwsh_has_unsafe_backtick(e):
        return False, False
    unwrapped = _agy_pwsh_strip_outer_parens(e)
    if unwrapped != e:
        return _agy_pwsh_eval_path_expr(unwrapped)
    if AGY_PWSH_SAFE_VAL_RE.match(e):
        unq = _agy_pwsh_strip_quotes(e).strip().lower()
        return True, unq.endswith("final-report.md")
    if AGY_PWSH_SAFE_ENC_RE.match(e) or _agy_pwsh_is_safe_text_expr(e):
        return True, False
    m_comb = AGY_PWSH_PATH_COMBINE_RE.match(e)
    if m_comb:
        parts = _agy_pwsh_split_commas(m_comb.group(1))
        if not parts or len(parts) < 2:
            return False, False
        if not all(AGY_PWSH_SAFE_VAL_RE.match(p) for p in parts):
            return False, False
        last = _agy_pwsh_strip_quotes(parts[-1]).strip().lower()
        return True, last.endswith("final-report.md")
    if re.match(r"^Join-Path\b", e, re.I):
        rest = re.sub(r"^Join-Path\b", "", e, count=1, flags=re.I).strip()
        toks = _agy_pwsh_tokenize(rest)
        if not toks:
            return False, False
        path_parts = []
        child_arg = None
        k = 0
        while k < len(toks):
            tk = toks[k]
            tl = tk.lower()
            if tl in ("-path", "-childpath", "-additionalchildpath"):
                if k + 1 >= len(toks) or not AGY_PWSH_SAFE_VAL_RE.match(toks[k + 1]):
                    return False, False
                val = toks[k + 1]
                path_parts.append(val)
                if tl in ("-childpath", "-additionalchildpath"):
                    child_arg = val
                k += 2
            elif tl.startswith("-"):
                return False, False
            elif AGY_PWSH_SAFE_VAL_RE.match(tk):
                path_parts.append(tk)
                k += 1
            else:
                return False, False
        if len(path_parts) < 2:
            return False, False
        tail_val = child_arg if child_arg is not None else path_parts[-1]
        return True, _agy_pwsh_strip_quotes(tail_val).strip().lower().endswith("final-report.md")
    return False, False


def _agy_pwsh_is_report_target(expr, pwsh_report_vars):
    e = expr.strip()
    if re.match(r"^\$[A-Za-z_][A-Za-z0-9_]*$", e):
        return e[1:].lower() in pwsh_report_vars
    is_safe, is_rpt = _agy_pwsh_eval_path_expr(e)
    return is_safe and is_rpt


def _agy_pwsh_is_report_write(stmt, pwsh_report_vars, piped=False):
    """Return True iff stmt is strictly a safe PowerShell write to final-report.md (literal, Join-Path, or tracked var)."""
    s = stmt.strip()
    if not s or "$(" in s or _agy_pwsh_has_unsafe_backtick(s):
        return False
    if not piped:
        pipe_idx = -1
        in_q = None
        depth = 0
        for idx, ch in enumerate(s):
            if in_q:
                if ch == in_q:
                    in_q = None
            elif ch in ("'", '"'):
                in_q = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "|" and depth == 0:
                pipe_idx = idx
                break
        if pipe_idx >= 0:
            lhs, rhs = s[:pipe_idx].strip(), s[pipe_idx + 1:].strip()
            if not _agy_pwsh_is_safe_text_expr(lhs):
                return False
            s = rhs
            piped = True
    if "|" in s:
        return False
    m_cmd = re.match(r"^(?:Set-Content|Out-File)\b(.*)$", s, re.I)
    if m_cmd:
        toks = _agy_pwsh_tokenize(m_cmd.group(1).strip())
        if not toks:
            return False
        target_expr = None
        positional = []
        k = 0
        while k < len(toks):
            tk = toks[k]
            if tk.startswith("-"):
                if ":" in tk:
                    flg, val = tk.split(":", 1)
                    fl = flg.lower()
                    if fl in _AGY_PWSH_WRITE_PATH_FLAGS:
                        target_expr = val
                    elif fl in _AGY_PWSH_WRITE_TEXT_FLAGS:
                        if not _agy_pwsh_is_safe_text_expr(val):
                            return False
                    elif fl in _AGY_PWSH_WRITE_VAL_FLAGS:
                        if not AGY_PWSH_SAFE_VAL_RE.match(val):
                            return False
                    elif fl in _AGY_PWSH_WRITE_SWITCH_FLAGS:
                        if val.lower() not in ("$true", "$false"):
                            return False
                    else:
                        return False
                    k += 1
                    continue
                fl = tk.lower()
                if fl in _AGY_PWSH_WRITE_SWITCH_FLAGS:
                    k += 1
                    continue
                if fl in _AGY_PWSH_WRITE_PATH_FLAGS:
                    if k + 1 >= len(toks):
                        return False
                    target_expr = toks[k + 1]
                    k += 2
                    continue
                if fl in _AGY_PWSH_WRITE_TEXT_FLAGS:
                    if k + 1 >= len(toks) or not _agy_pwsh_is_safe_text_expr(toks[k + 1]):
                        return False
                    k += 2
                    continue
                if fl in _AGY_PWSH_WRITE_VAL_FLAGS:
                    if k + 1 >= len(toks) or not AGY_PWSH_SAFE_VAL_RE.match(toks[k + 1]):
                        return False
                    k += 2
                    continue
                return False
            else:
                positional.append(tk)
                k += 1
        if target_expr is None:
            if not positional:
                return False
            target_expr = positional[0]
            rest_pos = positional[1:]
        else:
            rest_pos = positional
        if not _agy_pwsh_is_report_target(target_expr, pwsh_report_vars):
            return False
        for rp in rest_pos:
            if not _agy_pwsh_is_safe_text_expr(rp):
                return False
        return True
    if not piped:
        m_wat = AGY_PWSH_WRITEALLTEXT_RE.match(s)
        if m_wat:
            args = _agy_pwsh_split_commas(m_wat.group(1))
            if not args or len(args) not in (2, 3):
                return False
            if not _agy_pwsh_is_report_target(args[0], pwsh_report_vars):
                return False
            if not _agy_pwsh_is_safe_text_expr(args[1]):
                return False
            if len(args) == 3 and not AGY_PWSH_SAFE_ENC_RE.match(_agy_pwsh_strip_outer_parens(args[2])):
                return False
            return True
    return False


AGY_TRIVIAL_FINISH_SEG_RE = re.compile(r"^(?:(?:echo|printf|Write-Host|Write-Output)(?:\s.*)?|true|:)$", re.I)
AGY_SHELL_OPT_SEG_RE = re.compile(
    r"^(?:set(?:\s+(?:[-+][a-np-zA-NP-Z]*o\s+[A-Za-z_][A-Za-z0-9_-]*|[-+][a-np-zA-NP-Z]+))+"
    r"|setopt(?:\s+[A-Za-z_][A-Za-z0-9_-]*)+"
    r"|(?i:Set-StrictMode\s+(?:-Version\s+)?(?:Latest|[0-9]+(?:\.[0-9]+)?)))$"
)


def _agy_is_trivial_finish_segment(seg):
    """a harmless echo/printf/true or shell option prologue
    (`set -euo pipefail`, `setopt pipefail`, `Set-StrictMode -Version Latest`) next to `agy finish` is still a
    pure finish turn. Anything that runs another program, sets positional params, substitutes a command,
    redirects or pipes is not."""
    s = str(seg or "").strip()
    if any(t in s for t in ("$(", "`", ">", "<", "|")):
        return False
    return bool(AGY_TRIVIAL_FINISH_SEG_RE.match(s) or AGY_SHELL_OPT_SEG_RE.match(s))


def _agy_is_report_copy_segment(seg):
    """copying an existing final-report.md to final-report.md next to `agy finish`
    is strictly a local final-report write. Any other path, extra flag/arg, redirection, pipe, or substitution
    is rejected."""
    s = str(seg or "").strip()
    if not s or any(t in s for t in ("$(", "`", ">", "<", "|", "\n", "\r")):
        return False
    try:
        toks = shlex.split(s, posix=True)
    except ValueError:
        return False
    if not toks or toks[0] != "cp":
        return False
    args = [t for t in toks[1:] if t not in ("-f", "--force")]
    if len(args) != 2 or any(a.startswith("-") for a in args):
        return False
    return all(a.strip("'\"").lower().endswith("final-report.md") for a in args)


def _agy_pwsh_inline_heredoc_opener(line):
    """If line ends with an unquoted PowerShell here-string opener (@' or @\") preceded by a token delimiter,
    return (prefix, quote_char); otherwise return None."""
    r = str(line or "").rstrip(" \t")
    if len(r) < 2 or r[-2:] not in ("@'", '@"'):
        return None
    if len(r) > 2 and r[-3] not in " \t(,=+;&|{":
        return None
    prefix = r[:-2]
    in_q = None
    idx, n = 0, len(prefix)
    while idx < n:
        ch = prefix[idx]
        if in_q == "'":
            if ch == "'":
                if idx + 1 < n and prefix[idx + 1] == "'":
                    idx += 2
                    continue
                in_q = None
        elif in_q == '"':
            if ch == "`":
                idx += 2
                continue
            if ch == '"':
                in_q = None
        else:
            if ch == "#":
                return None
            if ch in ("'", '"'):
                in_q = ch
        idx += 1
    if in_q is not None:
        return None
    return prefix, r[-1]


def _agy_is_pure_finish_tool(cname, cargs):
    """Return True iff tool call is strictly the fast final-report.md write or routerctl agy finish."""
    if cname == "write_file":
        fpath = str((cargs or {}).get("Path") or (cargs or {}).get("path") or "").strip().strip("'\"")
        return fpath.lower().endswith("final-report.md")
    if cname != "run_command":
        return False
    cmdline = str((cargs or {}).get("CommandLine") or "").strip()
    if not cmdline or not AGY_FINISH_CMD_SUBSTR_RE.search(cmdline):
        return False
    lines = cmdline.splitlines()
    saw_finish = False
    pwsh_var_heredoc = False
    saw_pwsh_report_write = False
    pwsh_report_vars = set()
    i = 0
    while i < len(lines):
        ln = lines[i]
        m_hd = AGY_HEREDOC_REPORT_RE.match(ln)
        if m_hd:
            delim = m_hd.group(1) or m_hd.group(2)
            i += 1
            while i < len(lines) and lines[i].strip() != delim:
                i += 1
            if i < len(lines):
                i += 1
            continue
        m_bpy = AGY_BASH_PY_HEREDOC_RE.match(ln)
        if m_bpy:
            delim = m_bpy.group(1)
            j = i + 1
            while j < len(lines) and lines[j].strip() != delim:
                j += 1
            if j >= len(lines):
                return False
            if not _agy_is_pure_finish_python("\n".join(lines[i + 1:j])):
                return False
            saw_finish = True
            i = j + 1
            continue
        m_pw = AGY_PWSH_HEREDOC_START_RE.match(ln)
        if m_pw:
            var_lhs, q = m_pw.group(1), m_pw.group(2)
            close_tok = q + "@"
            j = i + 1
            while j < len(lines) and not (
                lines[j].startswith(close_tok)
                and (len(lines[j]) == 2 or lines[j][2] in " \t),;|+&")
            ):
                j += 1
            if j >= len(lines):
                return False
            body = "\n".join(lines[i + 1:j])
            if q == '"' and "$(" in body:
                return False
            tail = lines[j][2:].strip()
            if var_lhs:
                pwsh_var_heredoc = True
                if not tail:
                    pwsh_report_vars.discard(var_lhs.lstrip("$").lower())
                    i = j + 1
                    continue
                ln = f"{var_lhs} = '' {tail}"
                i = j
            else:
                if AGY_PWSH_PIPE_PYTHON_RE.match(tail):
                    if not _agy_is_pure_finish_python(body):
                        return False
                    saw_finish = True
                    i = j + 1
                    continue
                if tail.startswith("|") and _agy_pwsh_is_report_write(tail[1:].strip(), pwsh_report_vars, piped=True):
                    saw_pwsh_report_write = True
                    i = j + 1
                    continue
                return False
        while True:
            inl = _agy_pwsh_inline_heredoc_opener(ln)
            if not inl:
                break
            prefix, q = inl
            close_tok = q + "@"
            j = i + 1
            while j < len(lines) and not (
                lines[j].startswith(close_tok)
                and (len(lines[j]) == 2 or lines[j][2] in " \t),;|+&")
            ):
                j += 1
            if j >= len(lines):
                return False
            body = "\n".join(lines[i + 1:j])
            if q == '"' and "$(" in body:
                return False
            ln = prefix + "''" + lines[j][2:]
            i = j
        stripped = ln.strip()
        if not stripped or stripped.startswith("#"):
            i += 1
            continue
        for seg in re.split(r"\s*(?:&&|\|\||;)\s*", stripped):
            s = seg.strip()
            if not s or s.startswith("#"):
                continue
            m_pa = AGY_PWSH_ASSIGN_LHS_RE.match(s)
            if m_pa:
                vname = m_pa.group(1).lower()
                is_safe, is_rpt = _agy_pwsh_eval_path_expr(m_pa.group(2))
                if not is_safe:
                    return False
                if is_rpt:
                    pwsh_report_vars.add(vname)
                else:
                    pwsh_report_vars.discard(vname)
                continue
            if AGY_SHELL_ASSIGN_RE.match(s):
                continue
            if _agy_pwsh_is_report_write(s, pwsh_report_vars, piped=False):
                saw_pwsh_report_write = True
                continue
            if AGY_PURE_FINISH_CMD_RE.match(s):
                saw_finish = True
                continue
            if _agy_is_trivial_finish_segment(s) or _agy_is_report_copy_segment(s):
                continue
            return False
        i += 1
    if pwsh_var_heredoc and not saw_pwsh_report_write:
        return False
    return saw_finish


def _agy_cmd_calls_finish(cmdline):
    """Return True iff a run_command actually invokes routerctl agy finish for this task
    (not a grep/source inspection or isolated temp-dir smoke test mentioning 'agy finish')."""
    cmd = str(cmdline or "").strip()
    if not cmd or not AGY_FINISH_CMD_SUBSTR_RE.search(cmd):
        return False
    if _agy_is_pure_finish_tool("run_command", {"CommandLine": cmd}):
        return True
    for seg in _agy_split_cmd_segments(cmd):
        shell_s = _agy_segment_shell_text(seg)
        for sub in re.split(r"\s*(?:&&|\|\||;)\s*", shell_s.strip()):
            if AGY_PURE_FINISH_CMD_RE.match(sub.strip()):
                return True
    # Fallback for non-pure inline Python scripts that invoke routerctl agy finish for THIS task
    # (excluding temp-dir smoke tests and read-only source inspections).
    if (re.search(r"\b(?:subprocess\.|os\.system\b)", cmd)
            and re.search(r"\b(?:ROUTER_TASK|final-report\.md)\b", cmd)
            and not re.search(r"\b(?:mkdtemp|TemporaryDirectory)\b", cmd)):
        return True
    return False


AGY_LOGIN_URL_RE = re.compile(
    r"https?://(?:[^\s\"'<>]*\.)?(?:"
    r"login\.microsoftonline\.(?:us|com)"
    r"|login\.microsoft\.(?:us|com)"
    r"|login\.live\.com"
    r"|login\.windows\.net"
    r"|microsoft\.com/devicelogin"
    r"|dash\.cloudflare\.com/oauth2"
    r"|accounts\.google\.com"
    r"|github\.com/login"
    r"|auth0\.com/authorize"
    r"|okta\.com/oauth2"
    r")|https?://[^\s\"'<>]+(?:/oauth2?/authorize|/saml2?/)",
    re.I,
)
AGY_PORTAL_URL_RE = re.compile(
    r"https?://([a-z0-9.-]*(?:"
    r"portal\.azure\.(?:us|com)"
    r"|admin\.microsoft\.(?:us|com)"
    r"|portal\.office\.(?:us|com)"
    r"|console\.aws\.amazon\.com"
    r"|console\.cloud\.google\.com"
    r"|dash\.cloudflare\.com"
    r"))",
    re.I,
)
AGY_FC_RELOAD_CODE_RE = re.compile(
    r"\b(?:location\.reload|window\.location\.reload|history\.go\s*\(\s*0\s*\)"
    r"|location\.(?:replace|assign)\s*\(|location\.href\s*=)",
    re.I,
)
AGY_ROUTERCTL_SIGNIN_CMD_RE = re.compile(
    r"""(?:^|[;&|\n])\s*(?:["']?(?:\S*/)?python3?(?:\.\d+)?["']?\s+)?["']?(?:\S*/)?routerctl(?:\.py)?["']?\s+signin\b""",
    re.M,
)
AGY_PORTAL_SITE_HINTS = (
    ("portal.azure", ("azure", "portal.azure")),
    ("admin.microsoft", ("admin.microsoft", "microsoft 365", "m365")),
    ("console.aws.amazon.com", ("aws", "aws console")),
    ("console.cloud.google.com", ("gcp", "google cloud")),
    ("dash.cloudflare.com", ("cloudflare",)),
)


def _agy_parse_signin_flags(cmdline):
    """Extract --site, --url, --browser, --code, --how from a routerctl signin command."""
    flags = {"site": "", "url": "", "browser": "", "code": "", "how": ""}
    cleaned = re.sub(r"\\\r?\n\s*", " ", cmdline)
    m = AGY_ROUTERCTL_SIGNIN_CMD_RE.search(cleaned)
    if not m:
        return flags
    tail = cleaned[m.end():]
    tail = re.split(r"(?:&&|\|\||;|\n)", tail, maxsplit=1)[0]
    try:
        toks = shlex.split(tail)
    except ValueError:
        toks = tail.split()
    i = 0
    while i < len(toks):
        tok = toks[i]
        for key in flags:
            opt = f"--{key}"
            if tok == opt and i + 1 < len(toks):
                flags[key] = toks[i + 1]
                i += 1
                break
            if tok.startswith(opt + "="):
                flags[key] = tok.split("=", 1)[1]
                break
        i += 1
    return flags


def _agy_extract_fc_url(out_text, fallback_url=""):
    """Extract the page URL from a firefox-control tool output (or fallback argument)."""
    m_json = re.search(r'"url"\s*:\s*"(https?://[^"]+)"', out_text)
    if m_json:
        return m_json.group(1)
    m_url = re.search(r"https?://[^\s\"'<>]+", out_text)
    if m_url:
        return m_url.group(0).rstrip(".,);]")
    return fallback_url or ""


def _agy_site_matches_host(site_lower, host_lower):
    if not site_lower or not host_lower:
        return False
    if host_lower in site_lower:
        return True
    for host_key, hints in AGY_PORTAL_SITE_HINTS:
        if host_key in host_lower and any(h in site_lower for h in hints):
            return True
    return False


def _agy_detect_unverified_portal_signins(actions):
    """Flag calls to `routerctl signin` for a firefox-control authenticated portal tab still on its
    portal domain without a prior reload (`location.reload()` / re-navigate) or redirect to a login host."""
    tab_state = {}
    violations = []
    for act in actions:
        if act.get("failed"):
            continue
        name = str(act.get("name") or "")
        args = act.get("args") if isinstance(act.get("args"), dict) else {}
        turn = int(act.get("turn") or 0)
        if name == "call_mcp_tool":
            if str(args.get("ServerName") or "").lower() != "firefox-control":
                continue
            tname = str(args.get("ToolName") or "").lower()
            targs = args.get("Arguments") if isinstance(args.get("Arguments"), dict) else {}
            out = str(act.get("output") or "")
            if tname == "list_tabs":
                for m_tab in re.finditer(r"\btab\s+(\d+):\s+.*?(https?://[^\s\"'<>]+)", out):
                    tid = int(m_tab.group(1))
                    url = m_tab.group(2).rstrip(".,);]")
                    st = tab_state.setdefault(tid, {"host": "", "url": "", "interacted": False,
                                                    "on_portal": False, "on_login": False, "reloaded_turn": 0})
                    st["url"] = url
                    if AGY_LOGIN_URL_RE.search(url):
                        st["on_login"], st["on_portal"] = True, False
                    else:
                        m_p = AGY_PORTAL_URL_RE.search(url)
                        if m_p:
                            st["host"], st["on_portal"], st["on_login"] = m_p.group(1).lower(), True, False
                continue
            raw_tid = targs.get("tab_id")
            if raw_tid is None and tname == "open_tab":
                m_open = re.search(r"\btab\s+(\d+)\b", out, re.I)
                raw_tid = m_open.group(1) if m_open else None
            if raw_tid is None:
                continue
            try:
                tid = int(raw_tid)
            except (TypeError, ValueError):
                continue
            st = tab_state.setdefault(tid, {"host": "", "url": "", "interacted": False,
                                            "on_portal": False, "on_login": False, "reloaded_turn": 0})
            prev_on_portal = st["on_portal"]
            st["interacted"] = True
            is_reload = (
                (tname == "run_script" and bool(AGY_FC_RELOAD_CODE_RE.search(str(targs.get("code") or ""))))
                or (tname == "navigate" and (prev_on_portal or str(targs.get("action") or "").lower() == "reload"))
                or (tname == "press_key" and str(targs.get("key") or "").lower() in ("f5", "r", "cmd+r", "ctrl+r", "meta+r"))
            )
            if is_reload:
                st["reloaded_turn"] = max(st["reloaded_turn"], turn)
            url = _agy_extract_fc_url(out, str(targs.get("url") or ""))
            if url:
                st["url"] = url
                if AGY_LOGIN_URL_RE.search(url):
                    st["on_login"], st["on_portal"] = True, False
                else:
                    m_p = AGY_PORTAL_URL_RE.search(url)
                    if m_p:
                        st["host"], st["on_portal"], st["on_login"] = m_p.group(1).lower(), True, False
            continue
        if name != "run_command":
            continue
        cmdline = str(args.get("CommandLine") or "")
        if not AGY_ROUTERCTL_SIGNIN_CMD_RE.search(cmdline):
            continue
        flags = _agy_parse_signin_flags(cmdline)
        if flags["code"]:
            continue
        if re.search(r"\b(?:powershell|connect-azaccount|connect-mggraph|az\s+login|cli|device\s+code)\b",
                     flags["how"], re.I):
            continue
        if flags["browser"] and "chrome" in flags["browser"].lower():
            continue
        if flags["url"] and AGY_LOGIN_URL_RE.search(flags["url"]):
            continue
        interacted_portal = [(tid, st) for tid, st in tab_state.items()
                             if st["interacted"] and st["on_portal"] and not st["on_login"]]
        if not interacted_portal:
            continue
        m_u = AGY_PORTAL_URL_RE.search(flags["url"]) if flags["url"] else None
        url_host = m_u.group(1).lower() if m_u else ""
        site_low = flags["site"].lower()
        if url_host:
            matched = [(tid, st) for tid, st in interacted_portal if st["host"] == url_host]
        elif site_low:
            matched = [(tid, st) for tid, st in interacted_portal if _agy_site_matches_host(site_low, st["host"])]
        else:
            matched = []
        if not matched and flags["browser"].lower() == "firefox" and url_host:
            matched = interacted_portal
        if not matched:
            continue
        verified_by_reload = any(0 < st["reloaded_turn"] < turn for _, st in matched)
        if not verified_by_reload:
            violations.append({
                "turn": turn,
                "site": flags["site"][:120],
                "url": flags["url"][:160],
                "tab_ids": sorted(tid for tid, _ in matched),
                "reason": "called routerctl signin on firefox-control portal tab without prior reload or redirect to a login host",
            })
    return violations


SELF_HEAL_IMMEDIATE_FPS = frozenset({
    "sleep_wake_hang", "task_hung", "task_timeout", "task_no_console",
    "task_no_result", "task_failed", "task_retry",
})
SELF_HEAL_RECURRENCE_FPS = frozenset({
    "truncation_loop", "stdout_truncation", "redundant_poll", "redundant_recheck", "double_emitted_report",
    "excessive_lookup_effort", "slow_model_mismatch", "missing_final_report",
    "hook_denial", "repeated_tool_errors", "silent_api_errors", "missing_progress_steps",
    "unverified_portal_signin",
})
SEVERITY_WEIGHT = {"high": 35, "medium": 15, "low": 5}


def self_heal_needed_hits(finding, threshold):
    """hits (this task plus the recent window) a recurring Tier 2 finding needs before a self-heal task is
    dispatched. 12 of 59 tasks were self-heal runs burning 24.5% of runtime, mostly on one-off low-severity hits, so:
    high severity -> 1 (at once), medium -> threshold - 1 (default 2), low -> threshold (default 3). Detection and
    scoring are unchanged; only the dispatch waits for a pattern."""
    t = max(1, int(threshold))
    sev = str((finding or {}).get("severity") or "medium").lower()
    return 1 if sev == "high" else (max(1, t - 1) if sev == "medium" else t)


def self_heal_cfg(conf=None):
    """Return effective self-heal settings merged with config/router.json and env overrides."""
    try:
        c = conf if conf is not None else (load(CONFIG, {}) or {})
    except (OSError, ValueError):
        c = {}
    out = {k: c.get(k, v) for k, v in SELF_HEAL_DEFAULTS.items()}
    env_on = os.environ.get("ROUTER_SELF_HEAL")
    if env_on is not None and env_on.strip() != "":
        out["self_heal"] = env_on.strip().lower() not in ("0", "false", "off", "no")
    if os.environ.get("ROUTER_SELF_HEAL_COOLDOWN"):
        try:
            out["self_heal_cooldown_seconds"] = float(os.environ["ROUTER_SELF_HEAL_COOLDOWN"])
        except ValueError:
            pass
    if os.environ.get("ROUTER_SELF_HEAL_THRESHOLD"):
        try:
            out["self_heal_recurrence_threshold"] = max(1, int(os.environ["ROUTER_SELF_HEAL_THRESHOLD"]))
        except ValueError:
            pass
    if os.environ.get("ROUTER_SELF_HEAL_MAX_CONCURRENT"):
        try:
            out["self_heal_max_concurrent"] = max(1, int(os.environ["ROUTER_SELF_HEAL_MAX_CONCURRENT"]))
        except ValueError:
            pass
    return out


def _safe_global_target(path):
    """Prevent a temp/selftest copy from touching real ~/.gemini/ files unless target is also in temp."""
    if _in_temp(HOME) and not _in_temp(path):
        return False
    return True


def agy_check_drift(conf=None):
    """Fast, zero-subprocess check for Tier 1 repairable router/agy config drift."""
    c = conf if conf is not None else (load(CONFIG, {}) or {})
    if engine_name(c) != "agy":
        return []
    drift = []
    # 1. agy rules in AGY_RULES vs HOME/config/agy-rules
    src_skills_dir = HOME / "config" / "agy-skills"
    if src_skills_dir.is_dir() and _safe_global_target(AGY_SKILLS):  # topic skills + retired rules
        bad = []
        for sname in expected_agy_skills():
            src_f, dst_f = src_skills_dir / sname / "SKILL.md", AGY_SKILLS / sname / "SKILL.md"
            try:
                if src_f.is_file():
                    want = render_agy_doc(read(src_f), dest_home=HOME).encode("utf-8")
                    if not dst_f.is_file() or dst_f.read_bytes().replace(b"\r\n", b"\n") != want:
                        bad.append(f"skill {sname}")
            except OSError:
                bad.append(f"skill {sname}")
        if _safe_global_target(AGY_RULES):
            bad += [f"retired {n}" for n, sk in RETIRED_AGY_RULES.items()
                    if (AGY_RULES / n).is_file() and (AGY_SKILLS / sk / "SKILL.md").is_file()]
            bad += [f"folded {n}" for n, tgt in FOLDED_AGY_RULES.items()
                    if (AGY_RULES / n).is_file() and (AGY_RULES / tgt).is_file()]
        for plugin, (_sk, names, _d) in AGY_PLUGIN_RULE_SKILLS.items():
            if _safe_global_target(AGY_PLUGINS):
                bad += [f"plugin rule {plugin}/{n}" for n in names if (AGY_PLUGINS / plugin / "rules" / n).is_file()]
        if bad:
            drift.append({
                "fingerprint": "drift_agy_skills", "category": "drift", "severity": "medium", "tier": 1,
                "detail": f"agy topic skills missing/drifted or always-on topic rules left over: {', '.join(bad[:6])}",
                "evidence": {"items": bad[:12]},
            })
    src_rules_dir = HOME / "config" / "agy-rules"
    if src_rules_dir.is_dir() and _safe_global_target(AGY_RULES):
        missing_or_stale = []
        for rname in expected_agy_rules():
            src_f, dst_f = src_rules_dir / rname, AGY_RULES / rname
            if not src_f.exists():
                continue
            if not dst_f.exists():
                missing_or_stale.append(rname)
            else:
                try:
                    want = render_agy_doc(read(src_f), dest_home=HOME).encode("utf-8")
                    if dst_f.read_bytes().replace(b"\r\n", b"\n") != want:
                        missing_or_stale.append(rname)
                except OSError:
                    missing_or_stale.append(rname)
        if missing_or_stale:
            drift.append({
                "fingerprint": "drift_agy_rules", "category": "drift", "severity": "medium", "tier": 1,
                "detail": f"missing or drifted agy rules in {AGY_RULES}: {', '.join(missing_or_stale)}",
                "evidence": {"files": missing_or_stale},
            })
    # 2. Router .agents/hooks.json (only when installed router has AGENTS.md and config/router.json)
    if (HOME / "AGENTS.md").exists() and CONFIG.exists() and not (HOME / "ROUTER.md").exists():
        hooks_path = HOME / ".agents" / "hooks.json"
        hdata = load(hooks_path)
        if not (isinstance(hdata, dict) and "router-stop" in hdata):
            drift.append({
                "fingerprint": "drift_agy_hooks", "category": "drift", "severity": "medium", "tier": 1,
                "detail": f"router-stop missing or invalid in {hooks_path}",
                "evidence": {"path": str(hooks_path)},
            })
    # 3. Global router-signin-guard in AGY_GLOBAL_HOOKS
    if (HOME / "bin" / "signin_hook.py").exists() and _safe_global_target(AGY_GLOBAL_HOOKS):
        ghooks = load(AGY_GLOBAL_HOOKS)
        guard = ghooks.get("router-signin-guard") if isinstance(ghooks, dict) else None
        guard_cmds = [
            h.get("command", "")
            for entry in (guard.get("PreToolUse") or [] if isinstance(guard, dict) else [])
            if isinstance(entry, dict)
            for h in (entry.get("hooks") or [])
            if isinstance(h, dict)
        ]
        guard_ok = any("bin/signin_hook.py" in str(cmd).replace("\\", "/") for cmd in guard_cmds)
        if not guard_ok:
            drift.append({
                "fingerprint": "drift_signin_guard", "category": "drift", "severity": "high", "tier": 1,
                "detail": f"router-signin-guard missing or invalid in {AGY_GLOBAL_HOOKS}",
                "evidence": {"path": str(AGY_GLOBAL_HOOKS)},
            })
    # 4. Untrusted folders under projects_root (strictly bounded by ensure_trusted_under_root)
    if c.get("auto_trust_projects_root", True) is not False and c.get("projects_root") and _safe_global_target(AGY_SETTINGS):
        rows = load(PROJECTS, []) or []
        root_str = str(Path(c["projects_root"]).expanduser().resolve()) if Path(c["projects_root"]).expanduser().is_dir() else ""
        untrusted = []
        for r in rows:
            rp = r.get("path", "")
            if not rp or not root_str:
                continue
            try:
                resolved = str(Path(rp).resolve())
            except OSError:
                continue
            if (resolved == root_str or resolved.startswith(root_str + os.sep)) and trusted(rp, c) is False:
                untrusted.append(r.get("name") or rp)
        if untrusted:
            drift.append({
                "fingerprint": "drift_project_trust", "category": "drift", "severity": "low", "tier": 1,
                "detail": f"{len(untrusted)} untrusted project folder(s) under projects_root: {', '.join(untrusted[:6])}",
                "evidence": {"untrusted": untrusted[:10]},
            })
    return drift


def agy_tier1_heal(conf, drift_findings):
    """Apply instant, zero-token deterministic Tier 1 repairs for safe router/agy config drift."""
    applied = []
    fps = {f.get("fingerprint") for f in drift_findings}
    if "drift_agy_rules" in fps and _safe_global_target(AGY_RULES):
        src_rules_dir = HOME / "config" / "agy-rules"
        if src_rules_dir.is_dir():
            AGY_RULES.mkdir(parents=True, exist_ok=True)
            copied = []
            for rname in expected_agy_rules():
                src_f, dst_f = src_rules_dir / rname, AGY_RULES / rname
                if src_f.exists():
                    try:
                        if not dst_f.exists() or src_f.read_bytes() != dst_f.read_bytes():
                            shutil.copy2(src_f, dst_f)
                            copied.append(rname)
                    except OSError:
                        pass
            if copied:
                applied.append(f"repaired agy_rules ({', '.join(copied)})")
    if "drift_agy_skills" in fps:
        try:
            changes = [m for m in agy_install_rules_and_skills(HOME) if not m.startswith("agy rule installed")]
            if changes:
                applied.append(f"repaired agy skills / retired topic rules ({len(changes)} change(s))")
        except OSError:
            pass
    if "drift_agy_hooks" in fps and CONFIG.exists():
        try:
            write_settings(conf)
            applied.append("regenerated .agents/hooks.json")
        except OSError:
            pass
    if "drift_signin_guard" in fps and (HOME / "bin" / "signin_hook.py").exists() and _safe_global_target(AGY_GLOBAL_HOOKS):
        try:
            ensure_agy_signin_guard(HOME)
            applied.append("restored router-signin-guard hook")
        except OSError:
            pass
    if "drift_project_trust" in fps and _safe_global_target(AGY_SETTINGS):
        try:
            added = auto_trust_projects_root(conf)
            if added:
                applied.append(f"trusted {len(added)} folder(s) under projects_root")
        except OSError:
            pass
    for msg in applied:
        daemon_log(f"self-heal tier1: {msg}")
    return applied


def agy_eval_run_dir(run_dir):
    """Deterministically inspect one agy run folder (result.json, events.jsonl, final-report.json)."""
    rd = Path(run_dir)
    res = load(rd / "result.json") or {}
    fin = load(rd / "final-report.json") or {}
    metrics = {
        "status": res.get("status", ""),
        "note": res.get("note", ""),
        "duration_seconds": float(res.get("duration_seconds") or 0.0),
        "turns": 0,
        "tool_calls": 0,
        "update_steps_calls": 0,
        "missing_turn1_update_steps": False,
        "premature_progress_clears": 0,
        "premature_progress_turns": [],
        "unverified_portal_signins": 0,
        "unverified_portal_signin_examples": [],
        "input_tokens": int((res.get("usage") or {}).get("input_tokens") or 0),
        "output_tokens": int((res.get("usage") or {}).get("output_tokens") or 0),
        "total_tokens": int((res.get("usage") or {}).get("total_tokens") or 0),
        "truncations": 0,
        "truncation_loops": 0,
        "truncation_examples": [],
        "short_polls": 0,
        "redundant_rechecks": 0,
        "redundant_recheck_examples": [],
        "double_emitted_report": False,
        "hook_denials": 0,
        "tool_errors": 0,
        "silent_api_errors": 0,
        "kql_errors": 0,
        "sleep_resumes": int(res.get("sleep_resumes") or 0),
        "sleep_wake_hang": False,
        "sleep_wake_detail": {},
    }
    ev_in_tok = ev_out_tok = 0
    calls_queue = []
    actions = []
    saw_truncation = False
    finish_active = False
    post_finish_text_len = 0
    recent_cmd_ts = 0.0
    turn1_update_steps = False
    has_non_finish_tool = False
    checklist_closed = False
    premature_turns = []
    bg_running = set()
    bg_timers = {}
    bg_actions = {}
    ev_path = rd / "events.jsonl"
    if ev_path.exists():
        for raw_line in read(ev_path).splitlines():
            if not raw_line.strip():
                continue
            try:
                ev = json.loads(raw_line)
            except ValueError:
                continue
            kind = ev.get("event")
            if kind == "sleep_resume":
                metrics["sleep_resumes"] += 1
                continue
            if kind != "agy_log":
                continue
            entry = ev.get("entry") or {}
            if not isinstance(entry, dict):
                continue
            typ = entry.get("type")
            if typ == "SYSTEM_MESSAGE":
                sc = str(entry.get("content") or "")
                if "All your subagents and background tasks have been stopped" in sc:
                    bg_running.clear()
                    bg_timers.clear()
                    bg_actions.clear()
                done_tids = AGY_BG_DONE_RE.findall(sc)
                m_bg_rc = re.search(r"Command exited with code\s+(\d+)\b", sc)
                bg_rc_failed = bool(m_bg_rc and int(m_bg_rc.group(1)) != 0)
                for tid in done_tids:
                    bg_running.discard(tid)
                    bg_timers.pop(tid, None)
                    bg_act = bg_actions.pop(tid, None)
                    if bg_act is not None and bg_rc_failed:
                        bg_act["failed"] = True
                ms = AGY_SYS_SENDER_RE.search(sc)
                if ms:
                    sender = ms.group(1)
                    if sender in bg_timers:
                        bg_running.discard(sender)
                        bg_timers.pop(sender, None)
                    for ttid, cond in list(bg_timers.items()):
                        if cond == "any" or cond == sender:
                            bg_running.discard(ttid)
                            bg_timers.pop(ttid, None)
                if not done_tids and "finished with result:" in sc and bg_running:
                    bg_running.pop()
                continue
            if typ == "PLANNER_RESPONSE":
                metrics["turns"] += 1
                turn_num = metrics["turns"]
                ev_in_tok += int(entry.get("input_tokens") or 0)
                ev_out_tok += int(entry.get("output_tokens") or 0)
                tcs = [c for c in (entry.get("tool_calls") or []) if isinstance(c, dict)]
                # Inspect update_steps first so parallel calls in either order reflect this turn's checklist state.
                turn_us_closed = None
                for tc in tcs:
                    if str(tc.get("name") or "") != "update_steps":
                        continue
                    cargs_u = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    steps_u = cargs_u.get("steps") if isinstance(cargs_u.get("steps"), list) else []
                    statuses_u = [str(s.get("status") or "").lower() for s in steps_u if isinstance(s, dict)]
                    if turn_num == 1 and statuses_u:
                        turn1_update_steps = True
                    if statuses_u:
                        turn_us_closed = all(st in ("done", "skipped", "failed") for st in statuses_u)
                if turn_us_closed is not None:
                    checklist_closed = turn_us_closed
                    if checklist_closed and bg_running and turn_num not in premature_turns:
                        premature_turns.append(turn_num)
                turn_called_finish = False
                for tc in tcs:
                    cname = str(tc.get("name") or "")
                    cargs = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    if cname == "update_steps":
                        metrics["update_steps_calls"] += 1
                    else:
                        metrics["tool_calls"] += 1
                        if not _agy_is_pure_finish_tool(cname, cargs):
                            has_non_finish_tool = True
                            if checklist_closed and turn_num not in premature_turns:
                                premature_turns.append(turn_num)
                    act = {"turn": turn_num, "name": cname, "args": cargs, "failed": False,
                           "checklist_closed": checklist_closed}
                    actions.append(act)
                    calls_queue.append((tc, act))
                    if cname == "read_file":
                        fpath = str(cargs.get("Path") or cargs.get("path") or "")
                        if AGY_STEP_OUT_RE.search(fpath):
                            metrics["truncation_loops"] += 1
                    elif cname == "manage_task":
                        if str(cargs.get("Action") or "").lower() == "status":
                            metrics["short_polls"] += 1
                    elif cname == "run_command":
                        cmdline = str(cargs.get("CommandLine") or "")
                        if _agy_cmd_calls_finish(cmdline):
                            finish_active = True
                            turn_called_finish = True
                if tcs and not turn_called_finish and any(str(tc.get("name") or "") != "update_steps" for tc in tcs):
                    finish_active = False
                if not tcs and finish_active:
                    content = str(entry.get("content") or "").strip()
                    post_finish_text_len = max(post_finish_text_len, len(content))
            elif typ == "GENERIC":
                content = str(entry.get("content") or "")
                body = _agy_generic_body(content)
                if calls_queue:
                    # Parallel update_steps calls finish instantaneously with "OK" and can emit GENERIC ahead of a slower run_command.
                    if body.strip() == "OK" and calls_queue[0][0].get("name") != "update_steps":
                        us_idx = next((i for i, (tc_q, _) in enumerate(calls_queue) if tc_q.get("name") == "update_steps"), None)
                        c, act = calls_queue.pop(us_idx) if us_idx is not None else calls_queue.pop(0)
                    else:
                        c, act = calls_queue.pop(0)
                else:
                    c, act = {}, None
                if c.get("name") == "update_steps":
                    continue
                if act is not None and c.get("name") == "call_mcp_tool":
                    act["output"] = body[:2500]
                c_args_g = (c.get("args") or {}) if isinstance(c, dict) else {}
                c_name_g = str(c.get("name") or "") if isinstance(c, dict) else ""
                step_key = f"step {entry.get('step_index', len(actions))}"
                is_bg_start = (
                    entry.get("status") == "RUNNING"
                    or (body.startswith("Tool is running as a background task") and c_name_g != "read_file")
                )
                if is_bg_start:
                    if not c_args_g.get("IsDaemon"):
                        m_bg = AGY_BG_RE.search(body)
                        tid = m_bg.group(1) if m_bg else step_key
                        bg_running.add(tid)
                        if act is not None:
                            bg_actions[tid] = act
                        if c_name_g == "schedule" or "Task Description: Timer:" in body:
                            bg_timers[tid] = str(c_args_g.get("TimerCondition") or "never")
                        if act is not None and act.get("checklist_closed") and act["turn"] not in premature_turns:
                            premature_turns.append(act["turn"])
                else:
                    bg_running.discard(step_key)
                    bg_timers.pop(step_key, None)
                    if c_name_g == "manage_task" and "No background tasks are currently running" in body:
                        bg_running.clear()
                        bg_timers.clear()
                is_trunc = body.startswith(AGY_TRUNC_MARK)
                if is_trunc:
                    metrics["truncations"] += 1
                    saw_truncation = True
                    if len(metrics["truncation_examples"]) < 5:
                        cargs_t = c.get("args") if isinstance(c.get("args"), dict) else {}
                        t_cmd = str(cargs_t.get("CommandLine") or cargs_t.get("Path") or cargs_t.get("path") or "")
                        t_cmd_1 = " ".join(t_cmd.split())
                        t_prev = ""
                        if "Command output:" in body:
                            for pl in body.split("Command output:", 1)[1].splitlines():
                                if pl.strip():
                                    t_prev = pl.strip()
                                    break
                        metrics["truncation_examples"].append({
                            "turn": act["turn"] if act else metrics["turns"],
                            "step": entry.get("step_index"),
                            "tool": str(c.get("name") or ""),
                            "cmd": clip_head_tail(t_cmd_1, 240),
                            "preview": clip(t_prev, 120),
                        })
                is_hook_denial = bool(AGY_HOOK_DENIAL_RE.match(body))
                if is_hook_denial:
                    metrics["hook_denials"] += 1
                m_rc = AGY_EXIT_CODE_RE.match(body)
                if not m_rc and is_trunc:
                    m_rc = AGY_TRUNC_EXIT_RE.search(body[:600])
                is_tool_err = not is_hook_denial and (
                    entry.get("status") == "ERROR" or AGY_STEP_ERR_RE.match(body)
                    or (m_rc and int(m_rc.group(1)) != 0)
                )
                if act is not None and (is_tool_err or is_hook_denial):
                    act["failed"] = True
                if is_tool_err:
                    metrics["tool_errors"] += 1
                # Detect silent API/KQL errors printed inside exit-0 run_command stdout (never read_file/diffs/tests)
                elif (c.get("name") == "run_command" and m_rc and int(m_rc.group(1)) == 0
                        and "Command output:" in body):
                    cmdline = str((c.get("args") or {}).get("CommandLine") or "")
                    if not AGY_SILENT_SKIP_CMD_RE.search(cmdline):
                        out_part = body.split("Command output:", 1)[1]
                        prev_http_idx = -2
                        for idx, ln in enumerate(out_part.splitlines()):
                            if AGY_CODE_LINE_RE.match(ln):
                                continue
                            if AGY_KQL_ERR_RE.search(ln):
                                metrics["kql_errors"] += 1
                                metrics["silent_api_errors"] += 1
                                if idx == prev_http_idx + 1:
                                    metrics["silent_api_errors"] -= 1
                            elif AGY_API_JSON_ERR_RE.search(ln):
                                metrics["silent_api_errors"] += 1
                                if idx == prev_http_idx + 1:
                                    metrics["silent_api_errors"] -= 1
                            elif AGY_HTTP_4XX_RE.search(ln):
                                metrics["silent_api_errors"] += 1
                                prev_http_idx = idx
    rechecks = _agy_detect_redundant_rechecks(actions)
    metrics["redundant_rechecks"] = len(rechecks)
    metrics["redundant_recheck_examples"] = rechecks[:10]
    metrics["missing_turn1_update_steps"] = bool(has_non_finish_tool and not turn1_update_steps)
    metrics["premature_progress_clears"] = len(premature_turns)
    metrics["premature_progress_turns"] = premature_turns[:10]
    unverified_signins = _agy_detect_unverified_portal_signins(actions)
    metrics["unverified_portal_signins"] = len(unverified_signins)
    metrics["unverified_portal_signin_examples"] = unverified_signins[:6]
    if metrics["total_tokens"] == 0 and (ev_in_tok or ev_out_tok):
        metrics["input_tokens"] = ev_in_tok
        metrics["output_tokens"] = ev_out_tok
        metrics["total_tokens"] = ev_in_tok + ev_out_tok
    # Double-emitted final report check: after calling `agy finish`, final chat reply should be a 1-line confirmation
    fin_len = len(str(fin.get("report") or ""))
    if fin_len > 0 and post_finish_text_len > 0:
        if post_finish_text_len >= 1200 or (fin_len >= 400 and post_finish_text_len >= 600 and post_finish_text_len >= fin_len * 0.4):
            metrics["double_emitted_report"] = True
    # Detect macOS sleep/wake false HUNG (large poll gap after wake vs idle limit)
    if metrics["status"] == "HUNG":
        m_hung = AGY_HUNG_IDLE_RE.search(metrics["note"] or "")
        if m_hung:
            idle_s, limit_s = int(m_hung.group(1)), int(m_hung.group(2))
            if idle_s >= 300 and idle_s > limit_s * 1.5:
                metrics["sleep_wake_hang"] = True
                metrics["sleep_wake_detail"] = {"idle_seconds": idle_s, "limit_seconds": limit_s}
        elif metrics["sleep_resumes"] > 0:
            metrics["sleep_wake_hang"] = True
            metrics["sleep_wake_detail"] = {"sleep_resumes": metrics["sleep_resumes"]}
    return metrics


def load_learnings(limit=0):
    """Read entries from state/learnings.jsonl (newest last)."""
    if not LEARNINGS.exists():
        return []
    rows = []
    for line in read(LEARNINGS).splitlines():
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows[-limit:] if limit and limit > 0 else rows


def append_learning_entry(entry):
    """Append one durable evaluation/self-heal record to state/learnings.jsonl."""
    STATE.mkdir(parents=True, exist_ok=True)
    with lock():
        with open(LEARNINGS, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")


def agy_self_heal_repo(conf=None):
    """Locate the local AgentRouter-Mac git source repository (strictly bounded to the router repo itself)."""
    c = conf if conf is not None else (load(CONFIG, {}) or {})
    repo_name = str(c.get("self_heal_repo") or SELF_HEAL_REPO).strip() or SELF_HEAL_REPO
    candidates = []
    for r in load(PROJECTS, []) or []:
        if str(r.get("name", "")).lower() == repo_name.lower() and r.get("path"):
            candidates.append(Path(r["path"]))
    root_str = c.get("projects_root")
    if root_str:
        candidates.append(Path(root_str).expanduser() / repo_name)
    candidates.append(HOME)
    seen = set()
    for cand in candidates:
        try:
            p = cand.expanduser().resolve()
        except OSError:
            continue
        if str(p) in seen:
            continue
        seen.add(str(p))
        if (p / "bin" / "routerctl.py").exists() and (p / "AGENTS.md").exists() and (p / "ROUTER.md").exists():
            rc_git, top = run("git", "-C", str(p), "rev-parse", "--show-toplevel")
            if rc_git == 0 and top.strip():
                return Path(top.strip())
    return None


def agy_recent_fingerprint_counts(window_tasks=20, max_age_seconds=7 * 86400):
    """Count recent occurrences of each finding fingerprint across state/learnings.jsonl."""
    now = time.time()
    counts = {}
    for row in load_learnings(limit=window_tasks):
        ts = float(row.get("evaluated_at") or 0.0)
        if ts and now - ts > max_age_seconds:
            continue
        for fp in set(row.get("fingerprints") or []):
            counts[fp] = counts.get(fp, 0) + 1
    return counts


def agy_self_heal(task, rec, eval_data, conf=None):
    """Bounded two-tier self-healing after a finished agy task.
    Tier 1: instant deterministic repair for safe router/agy config drift (0 tokens).
    Tier 2: bounded self-heal --worktree --no-self-heal task: at once for failures (SELF_HEAL_IMMEDIATE_FPS) and
    high-severity findings; for efficiency findings only once they recur (low severity on the
    self_heal_recurrence_threshold-th hit, default 3; medium one hit sooner, default 2) within the recent window."""
    c = conf if conf is not None else (load(CONFIG, {}) or {})
    sh = self_heal_cfg(c)
    result = {"enabled": bool(sh["self_heal"]), "tier1_applied": [], "tier2_dispatched": None,
              "tier2_fingerprints": [], "tier2_skipped_reason": ""}
    if not sh["self_heal"]:
        result["tier2_skipped_reason"] = "disabled"
        return result
    findings = eval_data.get("findings") or []
    # Tier 1: instant deterministic config drift repair (always safe, zero tokens)
    drift_findings = [f for f in findings if f.get("tier") == 1]
    if drift_findings:
        result["tier1_applied"] = agy_tier1_heal(c, drift_findings)
    # Hard anti-loop guard: NEVER spawn Tier 2 self-heal from a self-heal or --no-self-heal task
    if rec.get("self_heal") or rec.get("no_self_heal") or rec.get("self_heal_for"):
        result["tier2_skipped_reason"] = "anti_loop"
        return result
    # Never self-heal operator-closed consoles (ENDED)
    if rec.get("state") == "ended":
        result["tier2_skipped_reason"] = "operator_ended"
        return result
    # Identify Tier 2 eligible findings (severity-aware recurrence thresholds)
    tier2_findings = [f for f in findings if f.get("tier") == 2]
    if not tier2_findings:
        return result
    prior_counts = agy_recent_fingerprint_counts()
    threshold = int(sh["self_heal_recurrence_threshold"])
    eligible = []
    recurrence_map = {}
    for f in tier2_findings:
        fp = f.get("fingerprint", "")
        total_hits = prior_counts.get(fp, 0) + 1
        recurrence_map[fp] = total_hits
        if fp in SELF_HEAL_IMMEDIATE_FPS:
            eligible.append(f)
        elif fp in SELF_HEAL_RECURRENCE_FPS and total_hits >= self_heal_needed_hits(f, threshold):
            eligible.append(f)
    if not eligible:
        pending = [f"{f['fingerprint']} ({recurrence_map.get(f['fingerprint'], 1)}/{self_heal_needed_hits(f, threshold)})"
                   for f in tier2_findings if f.get("fingerprint") in SELF_HEAL_RECURRENCE_FPS]
        result["tier2_skipped_reason"] = f"below_recurrence_threshold ({', '.join(pending)})" if pending else "no_eligible_findings"
        return result
    # Concurrency & cooldown/dedup guardrails under lock
    now = time.time()
    cooldown = float(sh["self_heal_cooldown_seconds"])
    max_conc = int(sh["self_heal_max_concurrent"])
    with lock():
        st = load(SELF_HEAL_STATE, {}) or {}
        fp_state = st.get("fingerprints") if isinstance(st.get("fingerprints"), dict) else {}
        running_sh = [t for t in agy_tasks(open_only=False)
                      if t.get("self_heal") and t.get("state") == "running" and int(t.get("task", 0)) != int(task)]
        if len(running_sh) >= max_conc:
            result["tier2_skipped_reason"] = f"max_concurrent_reached (task {running_sh[0].get('task')})"
            return result
        active_fps = set()
        for rt in running_sh:
            for afp in (rt.get("self_heal_fingerprints") or []):
                active_fps.add(afp)
        to_heal = []
        for f in eligible:
            fp = f["fingerprint"]
            if fp in active_fps:
                continue
            prev_ts = float((fp_state.get(fp) or {}).get("last_dispatched") or 0.0)
            if prev_ts and (now - prev_ts) < cooldown:
                continue
            to_heal.append(f)
        if not to_heal:
            result["tier2_skipped_reason"] = "cooldown_or_duplicate"
            return result
        repo = agy_self_heal_repo(c)
        if not repo:
            result["tier2_skipped_reason"] = "router_repo_not_found"
            return result
        heal_fps = sorted({f["fingerprint"] for f in to_heal})
        # Reserve cooldown entries immediately so concurrent tasks cannot double-dispatch
        for fp in heal_fps:
            cur = fp_state.get(fp) or {}
            fp_state[fp] = {"last_dispatched": now, "count": int(cur.get("count") or 0) + 1, "source_task": int(task)}
        st["fingerprints"] = fp_state
        save(SELF_HEAL_STATE, st)
    # Build tightly scoped Tier 2 self-heal prompt
    fp_label = ", ".join(heal_fps[:3]) + (f" +{len(heal_fps) - 3}" if len(heal_fps) > 3 else "")
    sh_title = f"self-heal: {fp_label} (from task {task})"
    run_dir = rec.get("run_dir", "")
    eval_path = str(Path(run_dir) / "eval.json") if run_dir else ""
    finding_lines = "\n".join(
        f"- [{f.get('severity', 'medium').upper()}] {f['fingerprint']} "
        f"(hits={recurrence_map.get(f['fingerprint'], 1)}): {f.get('detail', '')}"
        for f in to_heal
    )
    me = str(Path(__file__).resolve())
    eval_cmd = f"{PY_CMD} {me} eval {task} --trace"
    ad_hoc_hint = "piping any ad-hoc `python3 - << 'PY' | outcap`"
    selftest_cmd = f"{PY_CMD} bin/routerctl.py selftest --quiet --part agy,agy-router"
    doctor_cmd = f"{PY_CMD} {me} doctor"
    sh_prompt = (
        f"Automated bounded self-heal task triggered by post-task evaluation of task {task} ({rec.get('title', '')}).\n\n"
        f"STRICT SCOPE: You may ONLY modify the {SELF_HEAL_REPO} repository ({repo}) and its installed agy rules/config. "
        f"NEVER touch external tenants, production deployments, or unrelated project repos.\n\n"
        f"STRICT ANTI-CHEAT RULE (NO MOVING THE GOALPOSTS):\n"
        f"- You MUST fix the actual worker behavior, rules, scripts, or prompts so future runs genuinely become faster and cleaner.\n"
        f"- You are STRICTLY FORBIDDEN from loosening evaluator thresholds, raising turn/token/duration limits, or carving out exemptions just to make slow or wasteful runs score CLEAN.\n"
        f"- You may ONLY touch an evaluator check for a proven parser bug (e.g., matching literal strings inside read_file source code or git diffs) — NEVER to excuse real extra turns, real slowness, real truncations, or real polling.\n\n"
        f"Forensic inputs:\n"
        f"- Originating task: {task} ({rec.get('title', '')}), state={rec.get('state')}, status={rec.get('status')}, "
        f"kind={rec.get('kind')}, model={rec.get('agy_model')}\n"
        f"- Run folder: {run_dir}\n"
        f"- Eval JSON: {eval_path}\n"
        f"- Learnings log: {LEARNINGS}\n\n"
        f"Detected findings to diagnose and fix:\n{finding_lines}\n\n"
        f"Steps:\n"
        f"1. Run `{eval_cmd}` first (compact forensic trace) and inspect {eval_path} and {run_dir} ({ad_hoc_hint}) to identify the exact root cause.\n"
        f"2. Implement a minimal, safe fix in {SELF_HEAL_REPO} (bin/routerctl.py or config/agy-rules/).\n"
        f"3. Add a focused regression check in bin/routerctl.py selftest covering this exact issue.\n"
        f"4. Verify once with `py_compile`, targeted selftest (`{selftest_cmd}`), and `{doctor_cmd}` (skip repetitive full multi-minute selftest passes unless editing shared test harness code).\n"
        f"5. ONLY if all checks pass: commit, merge to main, push to origin/main, install live into {HOME}, and verify doctor.\n"
        f"6. Summarize root cause, fix, verification, and what was learned in final-report.md and finish with `agy finish --state DONE`."
    )
    sh_model = str(sh.get("self_heal_model") or "gemini-4-neon-high")
    cmd = [sys.executable, me, "agy", "task", "--cwd", str(repo), "--worktree", "--kind", "fix",
           "--model", sh_model, "--no-self-heal", "--self-heal-for", str(task), "--title", sh_title]
    clean_env = {k: v for k, v in os.environ.items() if k not in SESSION_VARS + ("ROUTER_WORKER", "ROUTER_AGY_DIRECT")}
    clean_env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    try:
        p = subprocess.run(cmd, input=sh_prompt, capture_output=True, text=True, encoding="utf-8", errors="replace",
                           env=clean_env, timeout=90)
        out_txt = (p.stdout or "") + "\n" + (p.stderr or "")
        m_tid = re.search(r"^AGY_TASK (\d+)", out_txt, re.M)
        dispatched_id = int(m_tid.group(1)) if m_tid else None
        if dispatched_id:
            agy_task_update(dispatched_id, self_heal_fingerprints=heal_fps)
            with lock():
                st = load(SELF_HEAL_STATE, {}) or {}
                fp_state = st.get("fingerprints") or {}
                for fp in heal_fps:
                    if isinstance(fp_state.get(fp), dict):
                        fp_state[fp]["task"] = dispatched_id
                active = [x for x in (st.get("active") or []) if x != dispatched_id] + [dispatched_id]
                st["fingerprints"], st["active"] = fp_state, active[-20:]
                save(SELF_HEAL_STATE, st)
            result["tier2_dispatched"] = dispatched_id
            result["tier2_fingerprints"] = heal_fps
            daemon_log(f"self-heal tier2: dispatched task {dispatched_id} for task {task} [{fp_label}]")
        else:
            result["tier2_skipped_reason"] = f"dispatch_failed: {clip(out_txt.strip(), 160)}"
            daemon_log(f"self-heal tier2 dispatch failed for task {task}: {clip(out_txt.strip(), 200)}")
    except (OSError, subprocess.SubprocessError) as exc:
        result["tier2_skipped_reason"] = f"dispatch_error: {exc}"
        daemon_log(f"self-heal tier2 error for task {task}: {exc}")
    return result


def agy_evaluate_task(task, rec=None, write_eval=True, append_learning=True, run_self_heal=False):
    """Deterministically evaluate a finished agy task (zero LLM tokens), write eval.json,
    append state/learnings.jsonl, and optionally run bounded Tier 1 / Tier 2 self-healing."""
    rec = rec if rec is not None else (load(AGY_TASKS / f"{task}.json") or {})
    if not rec:
        return None
    conf = load(CONFIG, {}) or {}
    run_dirs = [rd for rd in (rec.get("runs") or []) if rd]
    if rec.get("run_dir") and rec["run_dir"] not in run_dirs:
        run_dirs.append(rec["run_dir"])
    agg = {
        "duration_seconds": round(float(rec["finished"] - rec["started"]), 1)
        if rec.get("finished") and rec.get("started") else 0.0,
        "runs": len(run_dirs) or (1 if rec.get("status") else 0),
        "retries": int(rec.get("retries") or 0),
        "turns": 0, "tool_calls": 0, "update_steps_calls": 0,
        "missing_turn1_update_steps": False, "premature_progress_clears": 0,
        "unverified_portal_signins": 0,
        "input_tokens": 0, "output_tokens": 0, "total_tokens": 0,
        "truncations": 0, "truncation_loops": 0, "short_polls": 0, "redundant_rechecks": 0,
        "double_emitted_report": False, "hook_denials": 0, "tool_errors": 0,
        "silent_api_errors": 0, "kql_errors": 0,
        "sleep_resumes": 0, "missing_final_report": False,
    }
    sleep_wake_hang = False
    sleep_wake_detail = {}
    recheck_examples = []
    truncation_examples = []
    premature_progress_turns = []
    unverified_signin_examples = []
    run_statuses = []
    per_run_statuses = []
    sum_dur = 0.0
    for rd in run_dirs:
        rm = agy_eval_run_dir(rd)
        if rm["status"]:
            run_statuses.append(rm["status"])
        per_run_statuses.append(rm["status"] or "NO_RESULT")
        sum_dur += rm["duration_seconds"]
        for k in ("turns", "tool_calls", "update_steps_calls", "premature_progress_clears",
                  "unverified_portal_signins",
                  "input_tokens", "output_tokens", "total_tokens",
                  "truncations", "truncation_loops", "short_polls", "redundant_rechecks",
                  "hook_denials", "tool_errors", "silent_api_errors", "kql_errors", "sleep_resumes"):
            agg[k] += rm[k]
        if rm.get("missing_turn1_update_steps"):
            agg["missing_turn1_update_steps"] = True
        if rm.get("premature_progress_turns"):
            premature_progress_turns.extend(rm["premature_progress_turns"])
        if rm.get("unverified_portal_signin_examples"):
            unverified_signin_examples.extend(rm["unverified_portal_signin_examples"])
        if rm.get("redundant_recheck_examples"):
            recheck_examples.extend(rm["redundant_recheck_examples"])
        if rm.get("truncation_examples"):
            truncation_examples.extend(rm["truncation_examples"])
        if rm["double_emitted_report"]:
            agg["double_emitted_report"] = True
        if rm["sleep_wake_hang"]:
            sleep_wake_hang = True
            sleep_wake_detail = rm["sleep_wake_detail"]
    if agg["duration_seconds"] <= 0.0 and sum_dur > 0.0:
        agg["duration_seconds"] = round(sum_dur, 1)
    state = rec.get("state", "")
    status = rec.get("status", "")
    final_state = rec.get("final_state", "")
    findings = []
    # Also detect sleep/wake hang from rec.note even if run_dir was absent
    if status == "HUNG" and not sleep_wake_hang:
        m_hung = AGY_HUNG_IDLE_RE.search(rec.get("note") or "")
        if m_hung:
            idle_s, limit_s = int(m_hung.group(1)), int(m_hung.group(2))
            if idle_s >= 300 and idle_s > limit_s * 1.5:
                sleep_wake_hang = True
                sleep_wake_detail = {"idle_seconds": idle_s, "limit_seconds": limit_s}
    # 1. Error / failure findings
    if sleep_wake_hang:
        findings.append({
            "fingerprint": "sleep_wake_hang", "category": "error", "severity": "high", "tier": 2,
            "detail": f"HUNG with large idle jump ({sleep_wake_detail}) — likely macOS sleep/wake clock jump",
            "evidence": sleep_wake_detail,
        })
    elif status == "HUNG" or "HUNG" in run_statuses:
        findings.append({
            "fingerprint": "task_hung", "category": "error", "severity": "high", "tier": 2,
            "detail": clip(rec.get("note") or "agy stopped as HUNG", 180),
            "evidence": {"status": status, "run_statuses": run_statuses},
        })
    if status == "TIMEOUT" or "TIMEOUT" in run_statuses:
        findings.append({
            "fingerprint": "task_timeout", "category": "error", "severity": "high", "tier": 2,
            "detail": clip(rec.get("note") or "agy ran past timeout limit", 180),
            "evidence": {"status": status, "timeout": rec.get("timeout")},
        })
    if status == "NO_CONSOLE" or "NO_CONSOLE" in run_statuses:
        findings.append({
            "fingerprint": "task_no_console", "category": "error", "severity": "high", "tier": 2,
            "detail": clip(rec.get("note") or "agy console window failed to start", 180),
            "evidence": {"window": rec.get("window", "")},
        })
    if status == "NO_RESULT" or "NO_RESULT" in run_statuses:
        findings.append({
            "fingerprint": "task_no_result", "category": "error", "severity": "high", "tier": 2,
            "detail": clip(rec.get("note") or "agy run returned no result", 180),
            "evidence": {"status": status},
        })
    if state == "failed" and not any(f["category"] == "error" for f in findings):
        findings.append({
            "fingerprint": "task_failed", "category": "error", "severity": "high", "tier": 2,
            "detail": clip(rec.get("note") or f"task failed ({status})", 180),
            "evidence": {"status": status},
        })
    # Flag task_retry only for an automatic retry (retries > 0) or an earlier run that did not
    # finish cleanly; legitimate `agy add` operator follow-ups add a second run after SUCCESS with retries=0.
    failed_earlier_runs = [s for s in per_run_statuses[:-1] if s not in ("SUCCESS", "ENDED", "NO_ANSWER")]
    if agg["retries"] > 0 or failed_earlier_runs:
        first_st = rec.get("first_status") or (failed_earlier_runs[0] if failed_earlier_runs else "?")
        findings.append({
            "fingerprint": "task_retry", "category": "error", "severity": "medium", "tier": 2,
            "detail": f"task required {agg['runs']} run(s) ({agg['retries']} retry, first_status={first_st})",
            "evidence": {"runs": agg["runs"], "retries": agg["retries"],
                         "first_status": first_st if first_st != "?" else ""},
        })
    if state == "done" and not rec.get("final_report"):
        agg["missing_final_report"] = True
        findings.append({
            "fingerprint": "missing_final_report", "category": "error", "severity": "medium", "tier": 2,
            "detail": "task finished without calling agy finish (missing final-report.json)",
            "evidence": {"final_state": final_state},
        })
    if agg["hook_denials"] > 0:
        findings.append({
            "fingerprint": "hook_denial", "category": "error", "severity": "medium", "tier": 2,
            "detail": f"{agg['hook_denials']} tool call(s) denied/held back by PreToolUse hook",
            "evidence": {"hook_denials": agg["hook_denials"]},
        })
    if agg["unverified_portal_signins"] > 0:
        findings.append({
            "fingerprint": "unverified_portal_signin", "category": "error", "severity": "medium", "tier": 2,
            "detail": (f"{agg['unverified_portal_signins']} unverified portal sign-in alert(s): called routerctl signin "
                       "on a firefox-control portal tab without a prior reload or redirect to a login host"),
            "evidence": {
                "unverified_portal_signins": agg["unverified_portal_signins"],
                "examples": unverified_signin_examples[:4],
            },
        })
    if agg["tool_errors"] >= (3 if state == "failed" else 4):
        findings.append({
            "fingerprint": "repeated_tool_errors", "category": "error", "severity": "low", "tier": 2,
            "detail": f"{agg['tool_errors']} non-zero/errored tool executions during task",
            "evidence": {"tool_errors": agg["tool_errors"]},
        })
    # 2. Inefficiency findings
    if agg["truncation_loops"] > 0:
        findings.append({
            "fingerprint": "truncation_loop", "category": "inefficiency", "severity": "medium", "tier": 2,
            "detail": f"{agg['truncations']} truncated tool output(s) followed by {agg['truncation_loops']} read_file output.txt loop(s)",
            "evidence": {"truncations": agg["truncations"], "truncation_loops": agg["truncation_loops"],
                         "examples": truncation_examples[:5]},
        })
    elif agg["truncations"] >= 1:
        findings.append({
            "fingerprint": "stdout_truncation", "category": "inefficiency", "severity": "low", "tier": 2,
            "detail": f"{agg['truncations']} tool output(s) exceeded truncation limit",
            "evidence": {"truncations": agg["truncations"], "examples": truncation_examples[:5]},
        })
    if agg["short_polls"] > 0:
        findings.append({
            "fingerprint": "redundant_poll", "category": "inefficiency", "severity": "medium", "tier": 2,
            "detail": f"{agg['short_polls']} redundant manage_task status polling turn(s)",
            "evidence": {"short_polls": agg["short_polls"]},
        })
    if agg["redundant_rechecks"] > 0:
        rc_labels = []
        for ex in recheck_examples:
            lbl = ex.get("key", "")
            if lbl and lbl not in rc_labels:
                rc_labels.append(lbl)
        lbl_tail = f" ({', '.join(rc_labels[:4])})" if rc_labels else ""
        findings.append({
            "fingerprint": "redundant_recheck", "category": "inefficiency", "severity": "medium", "tier": 2,
            "detail": f"{agg['redundant_rechecks']} redundant read-only re-check(s) without an intervening state change{lbl_tail}",
            "evidence": {"redundant_rechecks": agg["redundant_rechecks"], "examples": recheck_examples[:6]},
        })
    if agg["double_emitted_report"]:
        findings.append({
            "fingerprint": "double_emitted_report", "category": "inefficiency", "severity": "low", "tier": 2,
            "detail": "repeated full report in chat after calling agy finish",
            "evidence": {"double_emitted_report": True},
        })
    if state != "ended" and (agg["missing_turn1_update_steps"] or agg["premature_progress_clears"] > 0):
        p_reasons = []
        if agg["missing_turn1_update_steps"]:
            p_reasons.append("never called update_steps" if agg["update_steps_calls"] == 0 else "did not call update_steps on turn 1")
        if agg["premature_progress_clears"] > 0:
            t_tail = f" (turn {', '.join(str(t) for t in premature_progress_turns[:4])})" if premature_progress_turns else ""
            p_reasons.append(
                f"marked all update_steps done/skipped while active non-finish work was running "
                f"{agg['premature_progress_clears']} time(s){t_tail}"
            )
        findings.append({
            "fingerprint": "missing_progress_steps", "category": "inefficiency", "severity": "medium", "tier": 2,
            "detail": "; ".join(p_reasons),
            "evidence": {
                "update_steps_calls": agg["update_steps_calls"],
                "missing_turn1_update_steps": agg["missing_turn1_update_steps"],
                "premature_progress_clears": agg["premature_progress_clears"],
                "premature_progress_turns": premature_progress_turns[:6],
            },
        })
    kind = rec.get("kind", "")
    if agg["kql_errors"] >= 1 or agg["silent_api_errors"] >= (2 if kind == "lookup" else 3):
        findings.append({
            "fingerprint": "silent_api_errors", "category": "inefficiency", "severity": "medium", "tier": 2,
            "detail": (f"{agg['silent_api_errors']} silent API/query error(s) inside exit-0 command output "
                       f"(including {agg['kql_errors']} KQL syntax/semantic error(s))"),
            "evidence": {"silent_api_errors": agg["silent_api_errors"], "kql_errors": agg["kql_errors"]},
        })
    if kind == "lookup" and (
        agg["turns"] > 6
        or agg["duration_seconds"] > 120
        or agg["output_tokens"] > 15000
    ):
        findings.append({
            "fingerprint": "excessive_lookup_effort", "category": "inefficiency", "severity": "low", "tier": 2,
            "detail": (f"lookup task used {agg['turns']} turns, {int(round(agg['duration_seconds']))}s, "
                       f"and {agg['output_tokens']} output tokens"),
            "evidence": {"turns": agg["turns"], "duration_seconds": agg["duration_seconds"],
                         "output_tokens": agg["output_tokens"]},
        })
    wanted_lookup = str((conf.get("agy_models") or AGY_MODELS).get("lookup") or "")
    if (kind == "lookup" and wanted_lookup and rec.get("agy_model") and rec.get("agy_model") != wanted_lookup
            and not rec.get("model") and rec.get("agy_model") in ("gemini-4-neon-high", "gemini-4-neon-xhigh")):
        findings.append({
            "fingerprint": "slow_model_mismatch", "category": "inefficiency", "severity": "low", "tier": 2,
            "detail": f"lookup ran on {rec.get('agy_model')} instead of configured {wanted_lookup}",
            "evidence": {"used": rec.get("agy_model"), "configured": wanted_lookup},
        })
    # 3. Tier 1 router/agy config drift check
    findings.extend(agy_check_drift(conf))
    # Compute score and status
    deduction = sum(SEVERITY_WEIGHT.get(f.get("severity", "low"), 5) for f in findings)
    score = max(0, 100 - deduction)
    eval_status = "CLEAN" if not findings else "ISSUES"
    now = time.time()
    eval_data = {
        "task": int(task),
        "title": rec.get("title", ""),
        "kind": kind,
        "project": rec.get("project", ""),
        "agy_model": rec.get("agy_model", ""),
        "state": state,
        "status": status,
        "self_heal_task": bool(rec.get("self_heal")),
        "evaluated_at": now,
        "evaluated_est": est(now),
        "eval_status": eval_status,
        "score": score,
        "metrics": agg,
        "findings": findings,
        "fingerprints": [f["fingerprint"] for f in findings],
        "self_heal": {"enabled": bool(self_heal_cfg(conf)["self_heal"]), "tier1_applied": [],
                      "tier2_dispatched": None, "tier2_fingerprints": [], "tier2_skipped_reason": ""},
    }
    if write_eval and rec.get("run_dir") and Path(rec["run_dir"]).is_dir():
        save(Path(rec["run_dir"]) / "eval.json", eval_data)
    if run_self_heal and findings:
        eval_data["self_heal"] = agy_self_heal(task, rec, eval_data, conf=conf)
        if write_eval and rec.get("run_dir") and Path(rec["run_dir"]).is_dir():
            save(Path(rec["run_dir"]) / "eval.json", eval_data)
    compact_eval = {
        "eval_status": eval_status, "score": score, "evaluated_at": now,
        "metrics": {k: agg[k] for k in ("duration_seconds", "runs", "turns", "update_steps_calls",
                                        "premature_progress_clears", "truncations", "truncation_loops",
                                        "short_polls", "redundant_rechecks", "tool_errors", "hook_denials",
                                        "silent_api_errors", "kql_errors")},
        "fingerprints": eval_data["fingerprints"],
        "finding_count": len(findings),
        "self_heal": eval_data["self_heal"],
    }
    if write_eval:
        agy_task_update(task, eval=compact_eval)
    if append_learning:
        append_learning_entry({
            "task": int(task), "title": rec.get("title", ""), "kind": kind, "project": rec.get("project", ""),
            "agy_model": rec.get("agy_model", ""), "state": state, "status": status,
            "self_heal_task": bool(rec.get("self_heal")),
            "evaluated_at": now, "evaluated_est": eval_data["evaluated_est"],
            "eval_status": eval_status, "score": score,
            "metrics": compact_eval["metrics"],
            "fingerprints": eval_data["fingerprints"],
            "self_heal": eval_data["self_heal"],
            "run_dir": rec.get("run_dir", ""),
        })
    return eval_data


def agy_eval_line(ev):
    """Format the concise Eval: line shown in `routerctl agy report <n>`."""
    m = ev.get("metrics") or {}
    dur = int(round(float(m.get("duration_seconds") or 0)))
    runs = int(m.get("runs") or 1)
    turns = int(m.get("turns") or 0)
    truncs = int(m.get("truncations") or 0)
    errs = int(m.get("tool_errors") or 0) + int(m.get("hook_denials") or 0)
    if ev.get("eval_status") == "CLEAN":
        return f"Eval: CLEAN ({runs} run{'s' if runs != 1 else ''}, {dur}s, {turns} turns, {truncs} truncations, {errs} errors)"
    fps = ev.get("fingerprints") or [f.get("fingerprint", "") for f in (ev.get("findings") or [])]
    n_iss = len(fps) or int(ev.get("finding_count") or 0)
    sh = ev.get("self_heal") or {}
    parts = []
    if sh.get("tier1_applied"):
        parts.append("tier1: " + "; ".join(sh["tier1_applied"]))
    if sh.get("tier2_dispatched"):
        parts.append(f"dispatched self-heal task {sh['tier2_dispatched']}")
    elif sh.get("tier2_skipped_reason"):
        parts.append(sh["tier2_skipped_reason"])
    tail = f" — self-heal: {', '.join(parts)}" if parts else ""
    return f"Eval: {n_iss} issue{'s' if n_iss != 1 else ''} [{', '.join(fps)}] (score {ev.get('score', '?')}/100){tail}"


def cmd_eval(a):
    """Inspect or recompute the post-task evaluation for one agy task."""
    rec = load(AGY_TASKS / f"{a.task}.json")
    if not rec:
        sys.exit(f"no agy task {a.task}")
    ev_path = Path(rec["run_dir"]) / "eval.json" if rec.get("run_dir") else None
    ev = None
    if not a.recheck and ev_path and ev_path.exists():
        ev = load(ev_path)
    if not ev:
        ev = agy_evaluate_task(a.task, rec=rec, write_eval=True, append_learning=a.recheck,
                               run_self_heal=bool(getattr(a, "self_heal", False)))
    if a.json:
        print(json.dumps(ev, indent=2, ensure_ascii=False))
        return
    print(f"Task {a.task} ({rec.get('title', '')}) — {agy_eval_line(ev)}")
    m = ev.get("metrics") or {}
    print(f"Metrics: runs={m.get('runs', 0)} retries={m.get('retries', 0)} turns={m.get('turns', 0)} "
          f"tools={m.get('tool_calls', 0)} tokens={m.get('total_tokens', 0)} "
          f"(in={m.get('input_tokens', 0)} out={m.get('output_tokens', 0)}) dur={m.get('duration_seconds', 0)}s")
    print(f"Signals: truncations={m.get('truncations', 0)} truncation_loops={m.get('truncation_loops', 0)} "
          f"short_polls={m.get('short_polls', 0)} rechecks={m.get('redundant_rechecks', 0)} "
          f"double_emit={m.get('double_emitted_report', False)} "
          f"hook_denials={m.get('hook_denials', 0)} tool_errors={m.get('tool_errors', 0)} "
          f"silent_api={m.get('silent_api_errors', 0)} kql_err={m.get('kql_errors', 0)} "
          f"update_steps={m.get('update_steps_calls', 0)} premature_clear={m.get('premature_progress_clears', 0)} "
          f"missing_final={m.get('missing_final_report', False)}")
    if ev.get("findings"):
        print("Findings:")
        show_trace = bool(getattr(a, "trace", False))
        for f in ev["findings"]:
            print(f"  - [{f.get('severity', 'low')}] {f['fingerprint']} (tier {f.get('tier', 2)}): {f.get('detail', '')}")
            if show_trace:
                evid = f.get("evidence") if isinstance(f.get("evidence"), dict) else {}
                exs = evid.get("examples") if isinstance(evid.get("examples"), list) else []
                for ex in exs[:5]:
                    if not isinstance(ex, dict):
                        continue
                    if "cmd" in ex or "preview" in ex:
                        print(f"      turn={ex.get('turn', '?')} step={ex.get('step', '?')} tool={ex.get('tool', '?')} "
                              f"cmd={clip_head_tail(ex.get('cmd', ''), 240)!r} preview={clip(ex.get('preview', ''), 90)!r}")
                    elif "key" in ex:
                        print(f"      turn={ex.get('turn', '?')} key={clip(ex.get('key', ''), 120)}")
                if evid.get("premature_progress_turns"):
                    print(f"      premature_progress_turns={evid['premature_progress_turns']}")
    sh = ev.get("self_heal") or {}
    if sh.get("tier1_applied") or sh.get("tier2_dispatched") or sh.get("tier2_skipped_reason"):
        print(f"Self-heal: tier1={sh.get('tier1_applied') or []} "
              f"tier2_task={sh.get('tier2_dispatched')} note={sh.get('tier2_skipped_reason') or '-'}")
    if ev_path and ev_path.exists():
        print(f"File: {ev_path}")


def cmd_learnings(a):
    """Show recent post-task evaluations, recurring issue fingerprints, and applied self-heals."""
    rows = load_learnings()
    sh_state = load(SELF_HEAL_STATE, {}) or {}
    if a.issues:
        rows = [r for r in rows if r.get("eval_status") != "CLEAN"]
    shown = rows[-a.limit:] if a.limit > 0 else rows
    fp_counts = {}
    for r in rows:
        for fp in set(r.get("fingerprints") or []):
            fp_counts[fp] = fp_counts.get(fp, 0) + 1
    top_fps = sorted(fp_counts.items(), key=lambda kv: (-kv[1], kv[0]))
    if a.json:
        print(json.dumps({"total": len(rows), "showing": len(shown), "recurring_fingerprints": top_fps,
                          "self_heal_state": sh_state, "entries": shown}, indent=2, ensure_ascii=False))
        return
    sh_c = self_heal_cfg()
    print(f"Learnings: {len(rows)} evaluation(s) logged (self_heal={'on' if sh_c['self_heal'] else 'off'}, "
          f"cooldown={int(sh_c['self_heal_cooldown_seconds'])}s, max_concurrent={sh_c['self_heal_max_concurrent']}, "
          f"recurrence_threshold={sh_c['self_heal_recurrence_threshold']})")
    if top_fps:
        print("Recurring fingerprints: " + ", ".join(f"{fp}×{cnt}" for fp, cnt in top_fps[:10]))
    if not shown:
        print("No evaluation entries yet.")
        return
    for r in shown:
        sh = r.get("self_heal") or {}
        actions = []
        if sh.get("tier1_applied"):
            actions.append("tier1:" + ";".join(sh["tier1_applied"]))
        if sh.get("tier2_dispatched"):
            actions.append(f"tier2:task {sh['tier2_dispatched']}")
        elif sh.get("tier2_skipped_reason") and r.get("eval_status") != "CLEAN":
            actions.append(sh["tier2_skipped_reason"])
        fps_str = ",".join(r.get("fingerprints") or []) or "none"
        act_str = f" | {', '.join(actions)}" if actions else ""
        tag = " [self-heal]" if r.get("self_heal_task") else ""
        print(f"  task {r.get('task')} ({clip(r.get('title', ''), 36)}){tag} · {r.get('evaluated_est', '')} · "
              f"{r.get('eval_status', '?')} ({r.get('score', '?')}/100) · [{fps_str}]{act_str}")


def cmd_agy_stop(a):
    """Stop a running or lingering agy task and close its console window."""
    rec = load(AGY_TASKS / f"{a.task}.json")
    if not rec:
        sys.exit(f"no agy task {a.task}")
    key = rec.get("key", f"router-task{a.task}")
    # mark STOPPED and cancel any queued launch FIRST so supervise/runner cannot race into CRASHED or retry.
    (AGY_TASKS / f"{a.task}.start.json").unlink(missing_ok=True)
    changes = {"kept": 0}
    if rec.get("state") == "running":
        changes.update(state="ended", status="STOPPED", finished=time.time(), reported=time.time(),
                       note="stopped by the operator")
        track_update(a.task, ended=True)
    agy_task_update(a.task, **changes)
    if rec.get("pid"):
        _terminate_pid_if_matches(rec["pid"], ("agy", "supervise", str(a.task)))
    runs = agy_key_runs(key)
    for rd in runs:
        pid_file = rd / "agy.pid"
        agy_pid = 0
        if pid_file.exists():
            try:
                agy_pid = int(read(pid_file).strip())
            except ValueError:
                agy_pid = 0
        if not (rd / "result.json").exists() or (agy_pid and pid_alive(agy_pid)):
            write(rd / "stop", "stopped by operator")
        rpid_file = rd / "runner.pid"
        if rpid_file.exists():
            _terminate_pid_if_matches(read(rpid_file).strip(), ("agy", "run", "--task", str(a.task)))
        if agy_pid and agy_pid not in (os.getpid(), os.getppid()) and pid_alive(agy_pid):
            try:
                os.kill(agy_pid, signal.SIGTERM)
            except OSError:
                pass
    win_state = AGY_WINS / f"{key}.json"
    st = load(win_state) or {}
    if win_state.exists():
        save(win_state, {**st, "closing": True})
    if st.get("pid") and pid_alive(st["pid"]):
        try:
            wpid = int(st["pid"])
            if wpid not in (os.getpid(), os.getppid()):
                os.kill(wpid, signal.SIGTERM)
        except (OSError, ValueError):
            pass
    if st.get("tty") and not QUIET:
        time.sleep(0.5)
        close_window(st["tty"], agy_terminal())
    closed_items = []
    for i in items():
        if i["worker"] == key or i.get("agy_task") == a.task:
            update_item(i["id"], state="closed", note="agy task stopped")
            closed_items.append(i["id"])
    print(f"STOPPED agy {task_ref(a.task, rec.get('title', ''))}"
          + (f", closed items {' '.join(map(str, closed_items))}" if closed_items else "") + ".")


def cmd_agy_keep(a):
    """Keep an agy task's console window open until explicitly closed (or --off to release)."""
    rec = load(AGY_TASKS / f"{a.task}.json")
    if not rec:
        sys.exit(f"no agy task {a.task}")
    if a.off:
        agy_task_update(a.task, kept=0)
        print(f"RELEASED agy task {a.task}: its console window closes automatically after finishing.")
        return
    agy_task_update(a.task, kept=time.time())
    print(f"KEPT agy task {a.task}: its console window stays open until closed (`agy stop {a.task}` or `agy keep {a.task} --off`).")


def cmd_agy_close_idle(a):
    """Close any open agy console windows whose tasks have finished, are not kept open, and have no active turn."""
    closed, kept, active = [], [], []
    if not AGY_WINS.is_dir():
        print("No open agy windows.")
        return
    for p in sorted(AGY_WINS.glob("*.json")):
        st = load(p) or {}
        if st.get("closing") or not pid_alive(st.get("pid")):
            continue
        key = st.get("key") or p.stem
        rec = agy_task_for_worker(key)
        if rec and rec.get("state") == "running":
            continue
        if rec and rec.get("kept"):
            kept.append(key)
            continue
        runs = st.get("runs") or []
        if runs:
            last_rd = Path(runs[-1])
            agy_pid = read(last_rd / "agy.pid").strip() if (last_rd / "agy.pid").exists() else ""
            if agy_console_activity(last_rd, agy_pid=agy_pid).get("active"):
                active.append(key)
                continue
        save(p, {**st, "closing": True})
        try:
            wpid = int(st["pid"])
            os.kill(wpid, signal.SIGTERM)
        except (OSError, ValueError):
            pass
        if st.get("tty") and not QUIET:
            time.sleep(0.3)
            close_window(st["tty"], agy_terminal())
        closed.append(key)
    if closed:
        print("CLOSED " + ", ".join(closed))
    if kept:
        print("KEPT " + ", ".join(kept))
    if active:
        print("ACTIVE " + ", ".join(active))
    if not closed and not kept and not active:
        print("No idle agy windows to close.")


def cmd_agy_add(a):
    """More work for an agy task the router runs (AGY rule 1): agy gets it as a follow-up in the same conversation."""
    text = sys.stdin.read().strip() if not sys.stdin.isatty() else ""
    if not text:
        sys.exit("agy add needs the added work on stdin")
    ok, msg = agy_send(a.task, text)
    print(msg)
    if not ok:
        sys.exit(1)


_agy_daemon_prev_wall = 0.0
_agy_daemon_prev_mono = 0.0


def agy_tasks_check(now):
    """The daemon (every 5s): (1) an agy task whose supervisor is gone ends as FAILED, and
    (2) active running agy tasks are checked via run_dir/health.json so stalls, repeated error streaks,
    or dead/wedged runners are surfaced immediately via HEALTH events without interrupting healthy work."""
    global _agy_daemon_prev_wall, _agy_daemon_prev_mono
    mono_now = time.monotonic()
    woke_from_sleep = (_agy_daemon_prev_wall > 0.0 and agy_sleep_gap(now, _agy_daemon_prev_wall, mono_now, _agy_daemon_prev_mono) > 0.0)
    _agy_daemon_prev_wall, _agy_daemon_prev_mono = now, mono_now
    for t in agy_tasks():
        if t.get("state") != "running":
            continue
        if (now - t.get("started", now) > 30 and t.get("pid") and not pid_alive(t["pid"])):
            agy_task_update(t["task"], state="failed", status="SUPERVISOR_GONE", finished=now,
                            note="the router's agy supervisor stopped (for example the Mac restarted) before agy "
                                 "finished")
            track_update(t["task"], failed=True)
            with lock():
                emit("AGY", {"id": t["task"], "worker": "agy", "kind": "FAILED"}, f"({t.get('title', '')})")
            daemon_log(f"agy {task_ref(t['task'], t.get('title', ''))}: supervisor gone; FAILED")
            continue
        runs = agy_key_runs(t.get("key", ""))
        if not runs:
            continue
        rd = runs[-1]
        if (rd / "result.json").exists():
            continue
        hp = rd / "health.json"
        if not hp.exists():
            continue
        h = load(hp) or {}
        if not h:
            continue
        warn_msg = str(h.get("warning") or "").strip()
        h_state = str(h.get("state") or "")
        updated = float(h.get("updated") or 0)
        if not warn_msg and not woke_from_sleep and updated > 0 and h_state not in ("waiting", "done", "ended"):
            rpid = read(rd / "runner.pid").strip() if (rd / "runner.pid").exists() else ""
            if rpid and not pid_alive(rpid) and now - updated > 10:
                warn_msg = f"runner process (pid {rpid}) stopped unexpectedly"
            elif now - updated > AGY_HEALTH_STALE:
                warn_msg = f"no health heartbeat for {int(now - updated)}s"
        if warn_msg:
            prev_warn = str(t.get("last_health_warn") or "")
            prev_at = float(t.get("last_health_warn_at") or 0)
            if warn_msg != prev_warn or now - prev_at >= 120:
                agy_task_update(t["task"], last_health_warn=warn_msg, last_health_warn_at=now)
                with lock():
                    emit("HEALTH", {"id": t["task"], "worker": "agy", "kind": "WARN"},
                         f"({t.get('title', '')}) {warn_msg}")
                daemon_log(f"agy {task_ref(t['task'], t.get('title', ''))}: health warning: {warn_msg}")
        elif t.get("last_health_warn"):
            agy_task_update(t["task"], last_health_warn="", last_health_warn_at=0)
    try:
        agy_check_silent_stalls(now, woke_from_sleep=woke_from_sleep)
    except Exception as exc:
        print(f"agy silent-stall check failed: {exc}", file=sys.stderr, flush=True)
    try:
        agy_close_done_windows(now)
    except Exception as exc:
        print(f"agy done-window auto-close failed: {exc}", file=sys.stderr, flush=True)


def agy_close_done_windows(now=None, linger=None, unseen_linger=None):
    """Daemon backstop: auto-close any finished (DONE), non-kept agy worker tab whose idle grace period
    (AGY_LINGER / DONE_CLOSE once clicked/acknowledged, or AGY_UNSEEN_LINGER while still flashing unseen) has elapsed
    with no active turn, queued follow-up, or open waiting item.
    Signals agy_watch_window via closing=True so ONLY that worker's tab closes cleanly (never sibling tabs or router)."""
    now = time.time() if now is None else float(now)
    grace = AGY_LINGER if linger is None else float(linger)
    closed = []
    if not AGY_WINS.is_dir():
        return closed
    for p in sorted(AGY_WINS.glob("*.json")):
        st = load(p) or {}
        wpid = st.get("pid")
        if not wpid or not pid_alive(wpid):
            continue
        key = st.get("key") or p.stem
        rec = agy_task_for_worker(key)
        if not rec or rec.get("state") != "done" or rec.get("kept"):
            continue
        runs = st.get("runs") or []
        if not runs:
            continue
        last_rd = Path(runs[-1])
        agy_pid = read(last_rd / "agy.pid").strip() if (last_rd / "agy.pid").exists() else ""
        if st.get("closing"):
            # Escalation backstop if a wedged watch process ignored closing=True for >= 15s while still owning tty.
            c_at = float(st.get("closing_at") or 0)
            if c_at and (now - c_at) >= 15.0 and not st.get("closed_by_daemon"):
                can_now, _, _ = agy_console_linger_check(last_rd, now=now, linger=linger, agy_pid=agy_pid, unseen_linger=unseen_linger)
                if can_now:
                    if agy_pid and pid_alive(agy_pid):
                        try:
                            ap = int(agy_pid)
                            if ap not in (os.getpid(), os.getppid()):
                                os.kill(ap, signal.SIGTERM)
                        except (OSError, ValueError):
                            pass
                    _terminate_pid_if_matches(wpid, ("agy", "watch", "--window", key))
                    tty = str(st.get("tty") or "")
                    if tty and not QUIET:
                        time.sleep(0.3)
                        close_window(tty, agy_terminal())
                    with agy_win_lock(key):
                        cur = load(p) or {}
                        if cur.get("pid") == wpid:
                            save(p, {**cur, "closed_by_daemon": now})
                    closed.append(key)
            continue
        if agy_task_waiting(last_rd, key=key, task=rec.get("task") or 0):
            continue
        can_close, _, _ = agy_console_linger_check(last_rd, now=now, linger=linger, agy_pid=agy_pid, unseen_linger=unseen_linger)
        if not can_close:
            continue
        eff_grace = grace if (agy_flash_ack_read(last_rd) > 0 or (linger is not None and unseen_linger is None)) else max(float(unseen_linger) if unseen_linger is not None else AGY_UNSEEN_LINGER, grace)
        with agy_win_lock(key):
            cur = load(p) or {}
            if cur.get("pid") != wpid or cur.get("closing") or (cur.get("runs") or []) != runs:
                continue
            save(p, {**cur, "closing": True, "closing_at": now,
                     "closing_reason": f"idle {_linger_words(eff_grace)} after DONE"})
        daemon_log(f"auto-closing finished agy window {key} (task {rec.get('task')}): idle {eff_grace:.0f} s after DONE")
        closed.append(key)
    return closed


# the track record. One entry per task: the model and effort it ran on, whether agy did the work (and on
# which agy model), the kind of work, and how it ended. `track pick` reads it so the router can choose the model for a
# kind of work by how each one has done, once there is enough data, and falls back to MODEL AND EFFORT's table.
TRACK = STATE / "track.json"
KINDS = ["lookup", "research", "fix", "build", "document", "ops", "device", "plan", "review", "other"]
TRACK_MIN = int(os.environ.get("ROUTER_TRACK_MIN") or 5)  # finished tasks of a kind before the record decides
TRACK_GOOD = 0.8  # the share done first time, and not corrected, that counts as doing well
PICK_MODELS = ["sonnet", "opus"]  # what the record may choose among, cheapest first; agy is added when it has data
# until agy has TRACK_MIN finished tasks of a kind, the router sends it 1 in every `agy_share` standard tasks
# of that kind, so agy builds a record. The operator changes the share in one place: `agy_share` in config/router.json
# (0 turns it off). This is the default setup writes there.
AGY_SHARE = 3
# Routine read-only kinds run on a faster agy setting, the rest on agy's default.
# The operator changes it in one place: `agy_models` in config/router.json, kind -> agy model; a kind not listed runs
# on agy's default. When the lower setting's record for a kind falls below TRACK_GOOD over TRACK_MIN finished tasks,
# the kind moves one step up AGY_NEON, as `track pick` moves sonnet up to opus. This is the default setup writes there.
AGY_MODELS = {"lookup": "gemini-4-neon-medium"}
AGY_NEON = ["gemini-4-neon-low", "gemini-4-neon-medium", "gemini-4-neon-high", "gemini-4-neon-xhigh"]
# The kind of work, guessed from the task's words when the router did not name it: the operator's own quoted words
# first, then the whole text. First match wins.
KIND_GUESS = [
    ("device", r"\b(all|every|each) (of )?(the )?(our )?(pcs|computers|devices|"
               r"endpoints|macs|laptops|workstations|hosts|servers)\b"),
    ("document", r"\b(docx|word document|pdf|write-?up|sop|guide|one[- ]page|slides?|deck|spreadsheet|"
                 r"kb articles?|articles?|handout|memo|readme)\b"),
    ("ops", r"(?=.*\b(cloud|cluster|kubernetes|k8s|terraform|dns|firewall|iam|policy|policies|pipeline|deploy|"
            r"server|database|bucket|cdn)\b)(?=.*\b(change|set|assign|create|delete|remove|"
            r"disable|enable|apply|configure|close|resolve|approve|release|block|allow|tune|rotate)\b)"),
    ("fix", r"\b(fix|fixed|broken|error|errors|fails?|failing|failed|not working|does not work|doesn't work|bug|"
            r"repair|stopped working|crash\w*|will not|won't|cannot|can't|unable)\b"),
    ("research", r"\b(research|investigate|find out|why|analy[sz]e|compare|options|evaluate|figure out|look into|"
                 r"determine|recommend\w*)\b"),
    ("lookup", r"^\W*(when|who|what|which|how many|how (will|does|do|can|is|are|much)|is|are|was|were|did|does|do|"
               r"has|have|check|status|list|show|give me|tell me|so)\b|\?"),
    ("build", r"\b(build|create|add|make|implement|deploy|set up|setup|install|package|feature|app|update|change|"
              r"move|rename|remove|delete|put)\b"),
]


def guess_kind(text):
    words = " ".join(text.lower().split())
    quote = re.search(r'"([^"]{8,})"|“([^”]{8,})”', words[:600])
    for part in ([quote.group(1) or quote.group(2)] if quote else []) + [words[:1200]]:
        for kind, pattern in KIND_GUESS:
            if re.search(pattern, part):
                return kind
    return "other"


# Words in the operator's own words that say an earlier result was wrong (backfill and TALK lines only; the router
# marks a correction itself with `--corrects` or `track mark --corrected`).
CORRECTION_RE = re.compile(r"\b(wrong|incorrect|not what i|did not work|didn't work|does not work|doesn't work|"
                           r"not fixed|still (?:not|does not|doesn't|broken|wrong|failing|see|shows?)|should be able to|"
                           r"the point of this|never been a problem|looks off|why are you|you ignore|flaw|not correct|"
                           r"is not right|isn't right|you missed|redo)\b", re.I)


def agy_named(text):
    """True when the task says agy does the work (AGY step 3 puts that line first)."""
    return bool(re.search(r"\bsend (?:this|it)(?: task)? to agy\b|\b(?:for|use) agy\b", text, re.I))


def agy_default_model():
    """The model agy runs on when no --model is given: its own settings (resolved to a CLI model ID)."""
    name = (load(AGY_SETTINGS, {}) or {}).get("model") or ""
    if not name:
        return "default"
    return resolve_agy_model(name) or slug(name)


def track_load():
    return load(TRACK, {}) or {}


def track_update(task, keep=False, **fields):
    """Add or change task <task>'s entry. keep=True fills only fields that are still empty (the backfill), so it never
    overwrites what was recorded live."""
    if not task:
        return {}
    with lock():
        data = track_load()
        rec = data.get(str(task)) or {"task": int(task)}
        for k, v in fields.items():
            if not keep or rec.get(k) in (None, "", 0, False):
                rec[k] = v
        data[str(task)] = rec
        save(TRACK, data)
    return rec


def model_key(r):
    """The model a task's record is counted under: agy's model when agy did the work, else the window's model."""
    if r.get("agy"):
        return f"agy:{r.get('agy_model') or 'default'}"
    return r.get("model") or "unrecorded"


def track_outcomes(data):
    """Each task's outcome, from the items and events routerctl already keeps: automatic retries, GIVE_UP, and a
    window lost while it held the task. Saved back into the record so it is stored, not only shown."""
    retries, gave, lost = {}, set(), set()
    for i in items(open_only=False):
        t = i.get("task")
        if t and i.get("retry_step"):
            retries[t] = retries.get(t, 0) + 1
        if t and i.get("gave_up"):
            gave.add(t)
    try:
        lines = read(EVENTS).splitlines()
    except OSError:
        lines = []
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "LOST" and ev.get("kind") == "WINDOW_WORK":  # counted against its window's task
            if ev.get("id"):
                lost.add(ev["id"])
        elif ev.get("type") == "LOST":
            lost.update(int(n) for n in re.findall(r"\btask (\d+)\b", ev.get("more", "")) or [ev.get("id")] if n)
    for k, r in data.items():
        if not k.isdigit():  # a trial (`track trial`): its outcome was recorded with it
            continue
        t = int(k)
        r["retries"], r["gave_up"] = retries.get(t, 0) + int(r.get("agy_retries") or 0), t in gave
        r["lost"] = t in lost  # operator-ended agy consoles (`ended`) are cancelled, not model failures
        r["first_time"] = bool(r.get("done")) and not r["retries"] and not r["gave_up"] and not r["lost"]
        r["outcome"] = ("done" if r.get("done") else "gave up" if r["gave_up"] else "lost" if r["lost"] else
                        "ended" if r.get("ended") else "failed" if r.get("failed") else "open")
    return data


def track_refresh():
    with lock():
        data = track_outcomes(track_load())
        save(TRACK, data)
    return data


def track_stats(data, kind=None):
    """{(kind, model): counts}. Finished means it ended: done, gave up, or lost. Good means done first time and not
    corrected; the rate is good of finished."""
    stats = {}
    for r in data.values():
        if kind and r.get("kind") != kind:
            continue
        s = stats.setdefault((r.get("kind") or "other", model_key(r)), dict.fromkeys(
            ("tasks", "open", "finished", "done", "first", "good", "retried", "gave_up", "lost", "corrected"), 0))
        s["tasks"] += 1
        finished = r.get("outcome") in ("done", "gave up", "lost", "failed")
        s["finished"] += finished
        s["open"] += r.get("outcome") == "open"
        s["done"] += r.get("outcome") == "done"
        s["first"] += bool(r.get("first_time"))
        s["good"] += bool(r.get("first_time")) and not r.get("corrected")
        s["retried"] += bool(r.get("retries"))
        s["gave_up"] += bool(r.get("gave_up"))
        s["lost"] += bool(r.get("lost"))
        s["corrected"] += bool(r.get("corrected"))
    return stats


def rate(s):
    return s["good"] / s["finished"] if s and s["finished"] else 0.0


def record_words(key, s, kind):
    return f"{key}: {s['good']} of {s['finished']} {kind} tasks done first time" + \
        (f", {s['corrected']} corrected" if s["corrected"] else "")


def agy_share():
    try:
        return int(cfg().get("agy_share", AGY_SHARE))
    except (OSError, ValueError, TypeError):
        return AGY_SHARE


def agy_kind_model(data, kind):
    """(the agy model for a kind of work, why). The kind's setting in agy_models, moved one step up for
    each setting whose record for the kind is below TRACK_GOOD over TRACK_MIN finished tasks, never past the execution
    base (Plan-Mode Orchestrator defaults map to their direct execution model for non-plan tasks)."""
    raw_base = agy_default_model()
    base = raw_base if kind == "plan" else agy_non_plan_model(raw_base)
    mapped_orch = (base != raw_base)
    try:
        want = str((cfg().get("agy_models", AGY_MODELS) or {}).get(kind) or "")
    except (OSError, ValueError, TypeError, AttributeError):
        want = AGY_MODELS.get(kind, "")
    want = resolve_agy_model(want) if want.strip() else ""
    if not want or want == base:
        if mapped_orch:
            return base, f"direct execution model for {kind or 'this'} tasks (mapped from {raw_base} to avoid Plan-Mode PreToolUse blocks)"
        return base, f"agy's default for {kind or 'this'} tasks"
    why = f"agy_models in config/router.json runs {kind} tasks on {want}"
    stats = {m: s for (k, m), s in track_stats(data, kind).items() if k == kind}
    while want != base:
        s = stats.get(f"agy:{want}")
        if not s or s["finished"] < TRACK_MIN or rate(s) >= TRACK_GOOD:
            break
        up = AGY_NEON[AGY_NEON.index(want) + 1] if (want in AGY_NEON and base in AGY_NEON
                                                    and AGY_NEON.index(want) < AGY_NEON.index(base)) else base
        why = f"{record_words(f'agy:{want}', s, kind)}, below {TRACK_GOOD:.0%}, so one step up to {up}"
        want = up
    return want, why


def agy_turn(data, kind, stats):
    """(agy's finished tasks of this kind, the share, Claude tasks of this kind since agy's last) when agy's
    turn has come under the share, else None. Counts real tasks only: no trials, no sensitive tasks."""
    share, done = agy_share(), sum(s["finished"] for m, s in stats.items() if m.startswith("agy:"))
    if share < 1 or done >= TRACK_MIN:
        return None
    real = sorted((int(k), r) for k, r in data.items() if k.isdigit() and r.get("kind") == kind and not r.get("sensitive"))
    last = max((n for n, r in real if r.get("agy")), default=0)
    since = sum(n > last for n, r in real)
    return (done, share, since) if since >= share - 1 else None


def agy_on_kind(data, kind, best, reason):
    """A record pick of agy runs on the kind's agy setting, which steps up itself when its record is poor."""
    model, why = agy_kind_model(data, kind)
    return f"agy:{model}", "record", reason + ("" if best == f"agy:{model}" else f"; on {model}: {why}")


def track_pick(data, kind, default, sensitive=False):
    """(model, how, reason). Under engine='agy', always picks an agy model (from agy_models and the track record).
    Under engine='claude', balances Claude models and agy's share/record."""
    stats = {m: s for (k, m), s in track_stats(data, kind).items() if k == kind}
    enough = lambda m: m in stats and stats[m]["finished"] >= TRACK_MIN
    if engine_name() == "agy":
        try:
            configured = slug(str((cfg().get("agy_models", AGY_MODELS) or {}).get(kind) or ""))
        except (OSError, ValueError, TypeError, AttributeError):
            configured = slug(AGY_MODELS.get(kind, ""))
        model, why = agy_kind_model(data, kind)
        stepped = bool(configured and configured != model)
        agys = sorted((m for m in stats if m.startswith("agy:") and enough(m)), key=lambda m: -rate(stats[m]))
        s = stats.get(f"agy:{model}")
        if stepped:
            suffix = f" ({record_words(f'agy:{model}', s, kind)})" if (s and enough(f"agy:{model}")) else ""
            return f"agy:{model}", "record", why + suffix
        if s and enough(f"agy:{model}"):
            if rate(s) >= TRACK_GOOD:
                return f"agy:{model}", "record", record_words(f"agy:{model}", s, kind)
            better = [m for m in agys if m != f"agy:{model}" and rate(stats[m]) > rate(s)]
            if better:
                return better[0], "record", record_words(better[0], stats[better[0]], kind) + f"; {record_words(f'agy:{model}', s, kind)}"
        return f"agy:{model}", "table", why
    turn = None if sensitive else agy_turn(data, kind, stats)
    if turn:
        done, share, since = turn
        return f"agy:{agy_kind_model(data, kind)[0]}", "share", (
            f"agy has {done} finished {kind} task{'s' * (done != 1)} on record; 1 in every {share} standard {kind} tasks "
            f"goes to agy until it has {TRACK_MIN}, and {since} went to Claude since agy's last")
    agys = [] if sensitive else sorted((m for m in stats if m.startswith("agy:") and enough(m)), key=lambda m: -rate(stats[m]))
    d = stats.get(default)
    if not enough(default):
        if agys and rate(stats[agys[0]]) >= TRACK_GOOD:
            return agy_on_kind(data, kind, agys[0], record_words(agys[0], stats[agys[0]], kind))
        n = d["finished"] if d else 0
        return default, "table", (f"{default} has {n} finished {kind} task{'s' * (n != 1)} on record; "
                                  f"the record decides from {TRACK_MIN}")
    if agys and rate(stats[agys[0]]) >= max(rate(d), TRACK_GOOD):
        return agy_on_kind(data, kind, agys[0], record_words(agys[0], stats[agys[0]], kind)
                           + f" ({record_words(default, d, kind)})")
    if rate(d) >= TRACK_GOOD:
        return default, "record", record_words(default, d, kind)
    better = sorted((m for m in PICK_MODELS + agys if m != default and enough(m) and rate(stats[m]) > rate(d)),
                    key=lambda m: -rate(stats[m]))
    if better:
        return better[0], "record", record_words(better[0], stats[better[0]], kind) + f"; {record_words(default, d, kind)}"
    up = PICK_MODELS[PICK_MODELS.index(default) + 1] if default in PICK_MODELS[:-1] else ""
    if up and not enough(up):
        return up, "record", f"{record_words(default, d, kind)}, below {TRACK_GOOD:.0%}; {up} has no record for it yet"
    return default, "record", f"{record_words(default, d, kind)}, below {TRACK_GOOD:.0%}, and no model does better"


def cmd_track(a):
    data = track_refresh()
    if a.kind and a.kind not in KINDS:
        sys.exit(f"kind must be one of: {', '.join(KINDS)}")
    stats = track_stats(data, a.kind)
    if not data:
        print("No tasks on record yet. Run: routerctl track backfill")
        return
    guessed = sum(r.get("kind_source") != "router" for r in data.values())
    times = [r["dispatched"] for r in data.values() if r.get("dispatched")]
    span = f", {est(min(times), '%m/%d')} to {est(max(times), '%m/%d %Z')}" if times else ""
    trials = sum(bool(r.get("trial")) for r in data.values())
    print(f"Track record: {len(data)} tasks{span}, {trials} of them trials (`track trial`). Kind of work guessed from the "
          f"task's words for {guessed}, named by the router for {len(data) - guessed}. 'unrecorded' = dispatched before "
          f"the router recorded models (11/16).")
    print(f"First time = verified DONE with no retry, GIVE_UP or lost window. Rate = first time and not corrected, of "
          f"finished. The record decides a kind once a model has {TRACK_MIN} finished tasks of it.\n")
    head = ["Kind", "Model", "Tasks", "Open", "Finished", "1st time", "Retried", "Gave up", "Lost", "Corrected", "Rate"]
    rows = []
    for kind in KINDS:
        models = sorted((m for (k, m) in stats if k == kind), key=lambda m: -stats[(kind, m)]["tasks"])
        for n, m in enumerate(models):
            s = stats[(kind, m)]
            rows.append([kind if n == 0 else "", m, s["tasks"], s["open"], s["finished"], s["first"], s["retried"],
                         s["gave_up"], s["lost"], s["corrected"],
                         f"{s['good']}/{s['finished']} {rate(s):.0%}" if s["finished"] else "-"])
    widths = [max(len(str(r[i])) for r in rows + [head]) for i in range(len(head))]
    fmt = lambda r: "  ".join(str(c).ljust(widths[i]) if i < 2 else str(c).rjust(widths[i]) for i, c in enumerate(r))
    print(fmt(head))
    for r in rows:
        print(fmt(r))
    by_model = {}
    for (k, m), s in stats.items():
        t = by_model.setdefault(m, dict.fromkeys(s, 0))
        for f in s:
            t[f] += s[f]
    print("\nAll kinds: " + "; ".join(f"{m} {t['good']}/{t['finished']} first time of {t['tasks']} tasks"
                                      for m, t in sorted(by_model.items(), key=lambda x: -x[1]["tasks"])))


def cmd_track_task(a):
    r = track_refresh().get(str(a.task))
    if not r:
        sys.exit(f"task {a.task} is not on record")
    print(json.dumps(r, indent=1, ensure_ascii=False))


def cmd_track_pick(a):
    model, how, reason = track_pick(track_refresh(), a.kind, a.default, a.sensitive)
    agy = model.startswith("agy:")
    if agy and engine_name() == "agy":
        print(f"PICK {model} ({how}): {reason}. Dispatch with ./bin/routerctl agy task --model {model[4:]}")
    else:
        print(f"PICK {model} ({how}): {reason}" + (f". Send it to agy on {model[4:]} per AGY: the router runs it itself "
                                                   f"with ./bin/routerctl agy task, no Claude worker" if agy else ""))


def cmd_track_mark(a):
    if not track_load().get(str(a.task)):
        sys.exit(f"task {a.task} is not on record")
    changes = {}
    if a.kind:
        changes.update(kind=a.kind, kind_source="router")
    if a.corrected:
        changes.update(corrected=a.corrected, corrected_source="router")
    if a.not_corrected:
        changes.update(corrected="", corrected_source="router")
    if a.done:
        changes["done"] = time.time()
    if not changes:
        sys.exit("track mark needs --kind, --corrected, --not-corrected or --done")
    track_update(a.task, **changes)
    print(f"MARKED task {a.task}: " + ", ".join(f"{k}={v}" for k, v in changes.items() if not k.endswith("_source")))


def cmd_track_trial(a):
    """A test task run on purpose on one model or on agy, to give the record data: the operator, task 359, "do a few
    selective test of sending tasks to the different agents so that you can collect data and performance". Its
    result is checked against a known answer, so pass means done first time and fail means it failed."""
    with lock():
        n = next_id("next_trial")
    key, now, passed = f"trial-{n}", time.time(), a.result == "pass"
    rec = {"task": key, "title": a.title, "kind": a.kind, "kind_source": "router", "model": a.model,
           "effort": a.effort, "agy": bool(a.agy_model), "agy_model": slug(a.agy_model) if a.agy_model else "",
           "dispatched": now - (a.seconds or 0), "done": now if passed else 0, "trial": True, "source": "trial",
           "outcome": "done" if passed else "failed", "first_time": passed, "retries": 0, "gave_up": False,
           "lost": False, "corrected": "", "seconds": a.seconds, "note": a.note}
    with lock():
        data = track_load()
        data[key] = rec
        save(TRACK, data)
    print(f"TRIAL {key}: {model_key(rec)} {a.kind} {a.result}")


def mark_corrects(task, by, title):
    """Task <by> was sent because the operator said task <task>'s result was wrong."""
    if task and track_load().get(str(task)):
        track_update(task, corrected=f"task {by} ({title}) corrects it", corrected_source="router")


def iso_time(s):
    try:
        from datetime import datetime
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError):
        return 0.0


def router_transcript_events():
    """(time, kind, data) from the router's own session transcripts, oldest first: SPAWNED and TASK lines routerctl
    printed, DONE reports the router filed, and workers' DONE messages."""
    folder = Path(os.environ.get("ROUTER_OWN_TRANSCRIPTS") or CLAUDE_PROJECTS / re.sub(r"[^A-Za-z0-9]", "-", str(HOME)))
    out, uses = [], {}
    for path in sorted(folder.glob("*.jsonl")):
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                if not any(k in line for k in ("routerctl", "SPAWNED", "STATE: DONE", "TASK ")):
                    continue
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                t = iso_time(r.get("timestamp"))
                if r.get("type") not in ("user", "assistant") or not t:  # not request copies, which have no time
                    continue
                content = (r.get("message") or {}).get("content")
                parts = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
                for x in parts:
                    if not isinstance(x, dict):
                        continue
                    if x.get("type") == "tool_use" and x.get("name") == "Bash":
                        cmd = (x.get("input") or {}).get("command", "")
                        uses[x.get("id")] = cmd
                        for m in re.finditer(r"routerctl(?:\.py)? report (\S+) DONE([^\n;&|]*)", cmd):
                            n = re.search(r"--task[ =](\d+)", m.group(2))
                            out.append((t, "done", {"worker": m.group(1), "task": int(n.group(1)) if n else 0}))
                    elif x.get("type") == "tool_result" and x.get("tool_use_id") in uses:
                        cmd, c = uses[x["tool_use_id"]], x.get("content")
                        c = c if isinstance(c, str) else " ".join(y.get("text", "") for y in c or [] if isinstance(y, dict))
                        if re.search(r"routerctl(?:\.py)? spawn", cmd):
                            for m in re.finditer(r"^SPAWNED (\S+) task (\d+) \((.*?)\) automation=\S+"
                                                 r"(?: model=(\S+) effort=(\S+))?", c, re.M):
                                out.append((t, "spawn", {"worker": m.group(1), "task": int(m.group(2)),
                                                         "model": m.group(4) or "", "effort": m.group(5) or ""}))
                        w = re.search(r"routerctl(?:\.py)? task (\S+)", cmd)
                        m = re.search(r"^TASK (\d+) \(", c, re.M)
                        if w and m:
                            mm = re.search(r"^MODEL (\S+), effort (\S+):", c, re.M)
                            out.append((t, "task", {"worker": w.group(1), "task": int(m.group(1)),
                                                    "model": mm.group(1) if mm else "", "effort": mm.group(2) if mm else ""}))
                    elif x.get("type") == "text" and "STATE: DONE" in (x.get("text") or ""):
                        txt = x["text"]
                        for msg in re.split(r"<cross-session-message", txt)[1:]:
                            n = re.search(r"^TASK: (\d+)", msg, re.M)
                            if n and re.search(r"^STATE: DONE", msg, re.M) and re.search(r"^VERIFIED:", msg, re.M):
                                out.append((t, "worker_done", {"task": int(n.group(1))}))
    return sorted(out, key=lambda e: e[0])


def cmd_track_backfill(a):
    """Fill the record from what already exists: the saved task texts, the router's own transcripts (which window,
    model and effort ran each task, and the DONE reports it filed), the items (retries, GIVE_UP) and events (lost
    windows, the operator's words in a worker's window). Safe to run again: it fills only what is still empty."""
    texts = {int(p.stem): read(p) for p in TASKS.glob("*.md") if p.stem.isdigit()}
    found = {}
    current, window = {}, {}  # worker -> its latest task; worker -> (model, effort) its window started on
    for t, kind, d in router_transcript_events():
        task = d.get("task") or current.get(d.get("worker"), 0)
        if not task:
            continue
        rec = found.setdefault(task, {})
        if kind in ("spawn", "task"):
            if kind == "spawn" and d["model"]:
                window[d["worker"]] = (d["model"], d["effort"])
            model, effort = (d["model"], d["effort"]) if d["model"] else window.get(d["worker"], ("", ""))
            current[d["worker"]] = task
            rec.setdefault("worker", d["worker"])
            rec.setdefault("dispatched", t)
            if model and not rec.get("model"):
                rec.update(model=model, effort=effort)
        elif kind in ("done", "worker_done"):
            rec.setdefault("done", t)
    filled = 0
    for task in sorted(set(texts) | set(found)):
        text, rec = texts.get(task, ""), found.get(task, {})
        fields = {"title": task_title(text), "worker": rec.get("worker", ""), "model": rec.get("model") or "",
                  "effort": rec.get("effort") or "", "dispatched": rec.get("dispatched") or 0,
                  "done": rec.get("done") or 0, "kind": guess_kind(text), "kind_source": "guessed",
                  "agy": agy_named(text), "source": "backfill"}
        if fields["agy"]:
            fields["agy_model"] = agy_default_model()
        track_update(task, keep=True, **fields)
        filled += 1
    corrected = 0
    data = track_load()
    for task, text in texts.items():  # a later task whose operator words say an earlier result was wrong
        head = text[:1500]
        ref = next((int(n) for n in re.findall(r"\btask (\d+)\b", head[:600]) if int(n) < task), 0)
        quoted = " ".join(m[0] or m[1] for m in re.findall(r'"([^"]{3,})"|“([^”]{3,})”', head))
        if ref and str(ref) in data and not data[str(ref)].get("corrected_source") and (
                head.lower().startswith("correction to task") or CORRECTION_RE.search(quoted)):
            track_update(ref, corrected=f"guessed from task {task}'s wording: {task_title(text)[:80]}",
                         corrected_source="guessed")
            corrected += 1
    try:
        lines = read(EVENTS).splitlines()
    except OSError:
        lines = []
    for line in lines:  # the operator's words in a worker's own window
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        said = re.search(r'you said "(.*?)"', ev.get("more", "")) if ev.get("type") == "TALK" else None
        rec = data.get(str(ev.get("id")))
        if said and rec and rec.get("done") and not rec.get("corrected_source") and CORRECTION_RE.search(said.group(1)):
            track_update(ev["id"], corrected=f"guessed from the operator's words in its window: {said.group(1)[:80]}",
                         corrected_source="guessed")
            corrected += 1
    data = track_refresh()
    print(f"BACKFILLED {filled} tasks: {sum(1 for r in data.values() if r.get('model'))} with a model, "
          f"{sum(1 for r in data.values() if r.get('done'))} done, {sum(1 for r in data.values() if r.get('agy'))} "
          f"run by agy, {corrected} marked corrected (guessed). Kinds are guessed from each task's words.")


# ---- selftest: the parts live in bin/routerctl_selftest.py and load only when selftest runs ----
def load_sibling(name):
    """Run a sibling file's code inside this module's namespace, from its cached bytecode (__pycache__)."""
    from importlib.machinery import SourceFileLoader
    path = Path(__file__).resolve().with_name(name)
    exec(SourceFileLoader(path.stem, str(path)).get_code(path.stem), globals())


def cmd_selftest(a):
    """Run the queue, hook, watch, daemon, trust, and auto-default paths in a scratch copy. Touches nothing live."""
    load_sibling("routerctl_selftest.py")
    return selftest_main(a)  # noqa: F821  (defined by routerctl_selftest.py)


def main(argv=None):
    for v in SESSION_VARS:  # everything routerctl starts (router, daemon, windows) starts as its own session
        os.environ.pop(v, None)
    for _s in (sys.stdout, sys.stderr):
        if hasattr(_s, "reconfigure"):
            try:
                _s.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass
    p = argparse.ArgumentParser(prog="routerctl")
    s = p.add_subparsers(dest="cmd", required=True)
    x = s.add_parser("setup"); x.add_argument("--root"); x.add_argument("--automation", choices=LEVELS); x.add_argument("--channel", choices=["imessage", "telegram", "none"]); x.add_argument("--engine", choices=ENGINE_CHOICES); x.add_argument("--yes", action="store_true"); x.set_defaults(fn=cmd_setup)
    x = s.add_parser("start"); x.add_argument("--in-window", action="store_true", help=argparse.SUPPRESS); x.set_defaults(fn=cmd_start)
    s.add_parser("doctor").set_defaults(fn=cmd_doctor)
    x = s.add_parser("selftest", help="every part at the same time, each in its own scratch copy"); x.add_argument("--part", default="", help="only these parts, comma-separated"); x.add_argument("--serial", action="store_true", help="all parts (or --part's) in one copy, one after another: the old full run"); x.add_argument("-q", "--quiet", action="store_true", help="omit individual PASS lines so passing output stays compact (<4 KB); always prints every FAIL"); x.add_argument("--skip-preamble", action="store_true", help=argparse.SUPPRESS); x.set_defaults(fn=cmd_selftest)
    x = s.add_parser("install"); x.add_argument("dest"); x.set_defaults(fn=cmd_install)
    x = s.add_parser("login-item"); x.add_argument("state", nargs="?", choices=["on", "off"]); x.set_defaults(fn=cmd_login_item)
    s.add_parser("scan").set_defaults(fn=cmd_scan)
    s.add_parser("projects").set_defaults(fn=cmd_projects)
    x = s.add_parser("automation"); x.add_argument("level", nargs="?", choices=LEVELS); x.set_defaults(fn=cmd_automation)
    x = s.add_parser("trusted"); x.add_argument("path"); x.set_defaults(fn=lambda a: sys.exit(0 if trusted(a.path) else 1))
    x = s.add_parser("spawn"); x.add_argument("project"); x.add_argument("--worktree", action="store_true"); x.add_argument("--automation", choices=LEVELS); x.add_argument("--model", choices=MODELS, help="the model the window runs on, chosen by the router from the task's difficulty"); x.add_argument("--effort", choices=EFFORTS, help="the effort level the window runs on"); x.add_argument("--title", default=""); x.add_argument("--retry", type=int, metavar="TASK", help="start task TASK again in a fresh window"); x.add_argument("--kind", choices=KINDS, help="the kind of work, for the track record"); x.add_argument("--corrects", type=int, metavar="TASK", help="this task was sent because the operator said TASK's result was wrong"); x.add_argument("--sensitive", action="store_true", help="keep sensitive/regulated tasks on the primary model without auto-share routing"); x.set_defaults(fn=cmd_spawn)
    x = s.add_parser("task"); x.add_argument("worker"); x.add_argument("--title", default=""); x.add_argument("--summary", default="", help="old name for --title"); x.add_argument("--kind", choices=KINDS, help="the kind of work, for the track record"); x.add_argument("--corrects", type=int, metavar="TASK", help="this task was sent because the operator said TASK's result was wrong"); x.add_argument("--sensitive", action="store_true", help="keep sensitive/regulated tasks on the primary model without auto-share routing"); x.set_defaults(fn=cmd_task)
    x = s.add_parser("adopt", help="a worker records work the operator ordered in its window as a router task"); x.add_argument("worker"); x.add_argument("--title", default=""); x.add_argument("--kind", choices=KINDS, help="the kind of work, for the track record"); x.set_defaults(fn=cmd_adopt)
    x = s.add_parser("report"); x.add_argument("worker"); x.add_argument("state", choices=["RUNNING", "DONE", "FAILED", "BLOCKED", "WAITING"]); x.add_argument("--summary", default=""); x.add_argument("--task", type=int, help="the task the report is about, from its TASK line"); x.set_defaults(fn=cmd_report)
    x = s.add_parser("item"); x.add_argument("--worker", required=True); x.add_argument("--kind", required=True, choices=["NEEDS_INPUT", "LOGIN", "BLOCKED", "FAILED"]); x.add_argument("--text", required=True); x.add_argument("--options", default=""); x.add_argument("--default", default=""); x.add_argument("--task", type=int, help="the task the report is about, from its TASK line"); x.set_defaults(fn=cmd_item)
    x = s.add_parser("signin", help="a worker tells the operator about a sign-in before it appears"); x.add_argument("--worker", default=""); x.add_argument("--task", type=int); x.add_argument("--site", default="", help="the tenant or site to sign in to"); x.add_argument("--account", default="", help="the account the operator must use"); x.add_argument("--why", default="", help="what the sign-in is needed for"); x.add_argument("--url", default="", help="the sign-in page; the operator's page links to it"); x.add_argument("--code", default="", help="a device code to enter"); x.add_argument("--how", default="", help="what opens, for example: an Azure PowerShell sign-in tab in Chrome"); x.add_argument("--browser", default="", help="the browser for the page, for example Firefox; default: the default web browser"); x.add_argument("--no-page", action="store_true", help="alert and raise the item, but open no page"); x.set_defaults(fn=cmd_signin)
    x = s.add_parser("close-window"); x.add_argument("worker"); x.add_argument("--force", action="store_true"); x.add_argument("--idle", action="store_true", help="for close idle: leave a kept window open"); x.set_defaults(fn=cmd_close_window)
    x = s.add_parser("keep"); x.add_argument("worker"); x.add_argument("--off", action="store_true", help="stop keeping the window open"); x.set_defaults(fn=cmd_keep)
    x = s.add_parser("close"); x.add_argument("id", type=int); x.add_argument("--note", default=""); x.add_argument("--answer", default="", help="the answer given: shown in the Results tab"); x.set_defaults(fn=cmd_close)
    x = s.add_parser("answered"); x.add_argument("--question", required=True, help="the operator's question, in their words"); x.add_argument("--answer", default="", help="the answer; otherwise read from stdin"); x.add_argument("--worker", default="", help="the worker whose report the answer came from"); x.add_argument("--task", type=int, help="that worker's task"); x.add_argument("--brief", default="", help="the answer in a short plain sentence or two: what the Results tab shows"); x.set_defaults(fn=cmd_answered)
    x = s.add_parser("nudge"); x.add_argument("worker"); x.set_defaults(fn=cmd_nudge)
    x = s.add_parser("retry"); x.add_argument("id", type=int); x.add_argument("--fresh", action="store_true", help="the worker cannot be reached: skip to a fresh window"); x.set_defaults(fn=cmd_retry)
    x = s.add_parser("mark"); x.add_argument("id", type=int); x.set_defaults(fn=cmd_mark)
    x = s.add_parser("set-chat"); x.add_argument("chat_id"); x.set_defaults(fn=cmd_set_chat)
    s.add_parser("queue").set_defaults(fn=cmd_queue)
    x = s.add_parser("questions"); x.add_argument("--watch", action="store_true", help="keep the list on screen: the router's Questions tab"); x.add_argument("--parent", type=int, default=0, help="exit when this process exits"); x.add_argument("--tab", action="store_true", help="open the Questions tab in the running router's iTerm2 window"); x.set_defaults(fn=cmd_tab)
    x = s.add_parser("results"); x.add_argument("--watch", action="store_true", help="keep the list on screen: the router's Results tab"); x.add_argument("--parent", type=int, default=0, help="exit when this process exits"); x.add_argument("--tab", action="store_true", help="open the Results tab in the running router's iTerm2 window"); x.add_argument("--full", action="store_true", help="print the entries in full: the worker's whole report, the whole answer"); x.add_argument("which", nargs="?", default="", help="with --full: one entry, by its number in the tab (r3) or its task (task47)"); x.set_defaults(fn=cmd_tab)
    x = s.add_parser("chatline"); x.add_argument("id", type=int); x.set_defaults(fn=cmd_chatline)
    x = s.add_parser("textfor"); x.add_argument("id", type=int); x.set_defaults(fn=cmd_textfor)
    s.add_parser("status").set_defaults(fn=cmd_status)
    x = s.add_parser("away"); x.add_argument("--set", choices=["on", "off", "auto"]); x.set_defaults(fn=cmd_away)
    x = s.add_parser("texts"); x.add_argument("--set", choices=["on", "off"]); x.set_defaults(fn=cmd_texts)
    x = s.add_parser("reply", help="send a text to the operator over the configured text channel (respects texts switch)"); x.add_argument("text", nargs="*"); x.set_defaults(fn=cmd_reply)
    x = s.add_parser("hook"); x.add_argument("kind"); x.set_defaults(fn=cmd_hook)
    x = s.add_parser("autoresume"); x.add_argument("worker"); x.add_argument("--transcript", default=""); x.add_argument("--offset", type=int, default=-1); x.add_argument("--n", type=int, default=1); x.add_argument("--app", default="Terminal"); x.add_argument("--error", default=""); x.set_defaults(fn=cmd_autoresume)
    x = s.add_parser("watch"); x.add_argument("--timeout", type=float, default=1740); x.add_argument("--interval", type=float, default=1); x.add_argument("--exit-on-event", action="store_true", help="print the first batch of events and exit immediately (wakes agy background run_command)"); x.add_argument("--stream", action="store_true", help="keep streaming events until timeout (Claude Monitor mode)"); x.set_defaults(fn=cmd_watch)
    x = s.add_parser("agy", help="send a task to agy (the Gemini agent CLI) and watch it live")
    y = x.add_subparsers(dest="agy_cmd", required=True)
    z = y.add_parser("run"); z.add_argument("prompt", help="the task for agy, or - to read it from stdin"); z.add_argument("--cwd", default="", help="the folder agy works in (default: this one)"); z.add_argument("--conversation", default="", help="continue this agy conversation"); z.add_argument("--idle", type=float, default=180, help="stop agy as hung after this many seconds with no output"); z.add_argument("--timeout", type=float, default=0, help="optional wall-clock cap in seconds (0 = unlimited while active; default: 0)"); z.add_argument("--model", default=""); z.add_argument("--mode", default="", choices=["", "accept-edits", "auto", "plan"]); z.add_argument("--effort", default=""); z.add_argument("--dangerously-skip-permissions", action="store_true", help="auto-approve all tool permission requests for router workers"); z.add_argument("--no-window", action="store_true", help=argparse.SUPPRESS); z.add_argument("--task", type=int, default=0, help="the router task agy works on (default: this worker's current task)"); z.set_defaults(fn=cmd_agy_run)
    z = y.add_parser("watch"); z.add_argument("run_dir", nargs="?", default=""); z.add_argument("--window", default="", help="the worker whose live agy window this is"); z.set_defaults(fn=cmd_agy_watch)
    z = y.add_parser("close-window"); z.add_argument("tty"); z.add_argument("--after", type=int, default=0, help="once this process has exited"); z.set_defaults(fn=cmd_agy_close_window)
    z = y.add_parser("result"); z.add_argument("run_dir", nargs="?", default=""); z.set_defaults(fn=cmd_agy_result)
    z = y.add_parser("task", help="the router sends a task to agy itself; agy's prompt on stdin"); z.add_argument("--title", default="", help="what the task is for, in plain words"); z.add_argument("--kind", choices=KINDS, help="the kind of work, for the track record"); z.add_argument("--project", default="", help="the project agy works in"); z.add_argument("--cwd", default="", help="or the folder agy works in"); z.add_argument("--worktree", action="store_true", help="run in an isolated git worktree for parallel tasks in the same repo"); z.add_argument("--model", default="", help="the agy model or alias (low|medium|high|xhigh|neon|carbon|hydrogen|opus|sonnet)"); z.add_argument("--dry-run", action="store_true", help="print agy's prompt and model and stop: nothing recorded, agy not started"); z.add_argument("--sensitive", action="store_true", help="mark task as sensitive/regulated"); z.add_argument("--idle", type=float, default=180, help="agy is hung after this many seconds with nothing new in its log"); z.add_argument("--timeout", type=float, default=0, help="optional wall-clock cap in seconds (0 = unlimited while active; default: 0)"); z.add_argument("--continues", type=int, default=0, metavar="TASK", help="continue agy task TASK in its own agy conversation: the operator's answer to items agy held, or more work after it ended"); z.add_argument("--no-self-heal", action="store_true", help="never trigger post-task Tier 2 self-healing for this task (anti-loop guard)"); z.add_argument("--self-heal-for", type=int, default=0, help=argparse.SUPPRESS); z.set_defaults(fn=cmd_agy_task)
    z = y.add_parser("supervise", help=argparse.SUPPRESS); z.add_argument("task", type=int); z.set_defaults(fn=cmd_agy_supervise)
    z = y.add_parser("report", help="an agy task's result, for the router to tell the operator"); z.add_argument("task", type=int); z.set_defaults(fn=cmd_agy_report)
    z = y.add_parser("add", help="more work for an agy task the router runs: a follow-up in the same conversation"); z.add_argument("task", type=int); z.set_defaults(fn=cmd_agy_add)
    z = y.add_parser("finish", help="agy's final report for its run: the runner uses it as agy's answer"); z.add_argument("task", type=int, nargs="?", default=0, help="the task (default: $ROUTER_TASK, or the run in $ROUTER_RUN_DIR)"); z.add_argument("--state", choices=["DONE", "NEEDS_INPUT", "BLOCKED", "FAILED"], default="DONE"); z.add_argument("--file", default="", help="the report (default: stdin)"); z.set_defaults(fn=cmd_agy_finish)
    z = y.add_parser("stop", help="stop a running or lingering agy task and close its console window"); z.add_argument("task", type=int); z.add_argument("--force", action="store_true"); z.set_defaults(fn=cmd_agy_stop)
    z = y.add_parser("keep", help="keep an agy task's console window open until explicitly closed"); z.add_argument("task", type=int); z.add_argument("--off", action="store_true"); z.set_defaults(fn=cmd_agy_keep)
    z = y.add_parser("close-idle", help="close any lingering finished agy console windows not marked kept"); z.set_defaults(fn=cmd_agy_close_idle)
    z = y.add_parser("prune-runs", help="apply run-log retention to agy-runs"); z.add_argument("--dry-run", action="store_true"); z.set_defaults(fn=cmd_agy_prune_runs)
    x = s.add_parser("daemon"); x.add_argument("--once", action="store_true"); x.set_defaults(fn=cmd_daemon)
    x = s.add_parser("track", help="each model's track record by kind of work"); x.add_argument("--kind", default=""); x.set_defaults(fn=cmd_track)
    y = x.add_subparsers(dest="track_cmd")
    z = y.add_parser("pick", help="the model the record picks for a kind of work"); z.add_argument("kind", choices=KINDS); z.add_argument("--default", required=True, choices=PICK_MODELS, help="the MODEL AND EFFORT table's choice"); z.add_argument("--sensitive", action="store_true", help="keep sensitive tasks on the primary model"); z.set_defaults(fn=cmd_track_pick)
    z = y.add_parser("mark", help="correct a task's record"); z.add_argument("task", type=int); z.add_argument("--kind", choices=KINDS); z.add_argument("--corrected", default="", help="the operator said its result was wrong: why"); z.add_argument("--not-corrected", action="store_true"); z.add_argument("--done", action="store_true"); z.set_defaults(fn=cmd_track_mark)
    z = y.add_parser("task", help="one task's record"); z.add_argument("task", help="a task number, or trial-<n>"); z.set_defaults(fn=cmd_track_task)
    z = y.add_parser("trial", help="record a test task run on purpose to build the record"); z.add_argument("--kind", required=True, choices=KINDS); z.add_argument("--model", default="", help="the Claude model, or the supervising model for agy"); z.add_argument("--effort", default=""); z.add_argument("--agy-model", default="", help="agy did the work, on this model"); z.add_argument("--title", required=True); z.add_argument("--result", required=True, choices=["pass", "fail"]); z.add_argument("--seconds", type=float, default=0); z.add_argument("--note", default=""); z.set_defaults(fn=cmd_track_trial)
    z = y.add_parser("backfill", help="fill the record from existing tasks, transcripts, items and events"); z.set_defaults(fn=cmd_track_backfill)
    x = s.add_parser("eval", help="inspect or recompute post-task performance/error evaluation"); x.add_argument("task", type=int); x.add_argument("--recheck", action="store_true", help="recompute evaluation from the run folder"); x.add_argument("--self-heal", action="store_true", help=argparse.SUPPRESS); x.add_argument("--json", action="store_true", help="print full eval.json payload"); x.add_argument("--trace", action="store_true", help="show compact forensic step examples for detected findings"); x.set_defaults(fn=cmd_eval)
    x = s.add_parser("learnings", help="show recent post-task evaluations, recurring fingerprints, and applied self-heals"); x.add_argument("--limit", type=int, default=15, help="number of recent evaluations to show"); x.add_argument("--issues", action="store_true", help="show only evaluations with issues"); x.add_argument("--json", action="store_true", help="print JSON summary"); x.set_defaults(fn=cmd_learnings)
    a = p.parse_args(argv)
    if a.cmd in ("install", "agy"):
        return a.fn(a)
    setup_dirs()
    if a.cmd == "hook":
        try:
            a.fn(a)
        except Exception as exc:  # a hook must never disturb the worker
            print(f"hook failed: {exc}", file=sys.stderr)
        return
    a.fn(a)


if __name__ == "__main__":
    main()
