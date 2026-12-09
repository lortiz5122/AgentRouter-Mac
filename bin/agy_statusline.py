#!/usr/bin/env python3
"""Claude Code-style compact bottom status bar for Antigravity CLI (agy) windows.

Used by both the router window (config/agy-router-settings.json) and every worker task
window (per-run agy-statusline-settings.json) on macOS.

Reads agy's StatusLineData JSON payload on stdin, incrementally parses cumulative token
usage and latest context size from agy's live conversation log (transcript_full.jsonl /
transcript.jsonl / $ROUTER_RUN_DIR/events.jsonl), estimates running cost from per-model
token pricing (including cached input), and prints a single compact UTF-8 line:

    Model · effort: high  Folder /path/to/Folder (branch)  ctx ████░░░░░░ 40% 80.0k/200.0k  in 120.5k out 4.2k  $0.42  ⏱ 3m 45s

Does NOT render a duplicate steps checklist (agy natively renders update_steps inline).
"""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import unicodedata

DIM, BOLD, RED, GREEN, CYAN, YELLOW, RESET = (
    "\x1b[2m", "\x1b[1m", "\x1b[31m", "\x1b[32m", "\x1b[36m", "\x1b[33m", "\x1b[0m",
)
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
EFFORT_SUFFIX_RE = re.compile(r"^(.*?)\s*\((low|medium|high|xhigh|max)\)\s*$", re.I)
MODEL_EFFORT_ID_RE = re.compile(r"^(.+?)-(low|medium|high|xhigh|max)$", re.I)
BLOCK_FULL = "\u2588"
BLOCK_EMPTY = "\u2591"
MIDDOT = "\u00b7"
STOPWATCH = "\u23f1"
ROUTER_TASK_SCAN_LIMIT = 50

# Explicit display names for known agy models (base ID without effort suffix -> display name)
MODEL_DISPLAY_NAMES = {
    "gemini-4-neon": "Gemini 4 Neon",
    "gemini-4-carbon": "Gemini 4 Carbon",
    "gemini-4-hydrogen": "Gemini 4 Hydrogen",
    "gemini-4-argon": "Gemini 4 Argon",
    "gemini-pro-orchestrator-neon": "Orchestrator (Neon)",
    "gemini-pro-orchestrator": "Orchestrator (Carbon)",
    "gemini-pro-orchestrator-argon": "Orchestrator (Argon)",
    "claude-opus-5-5": "Claude Opus 5.5",
    "claude-sonnet-5-5": "Claude Sonnet 5.5",
    "claude-opus-4-6": "Claude Opus 4.6",
    "claude-opus-4-5": "Claude Opus 4.5",
    "claude-sonnet-4-6": "Claude Sonnet 4.6",
    "claude-sonnet-4-5": "Claude Sonnet 4.5",
    "claude-haiku-4-5": "Claude Haiku 4.5",
}

# Per-1M-token USD pricing: (input, cache_read, cache_write, output)
# Checked in order against lowercased model id/name.
MODEL_PRICING = (
    ("claude-opus-4-0", (15.00, 1.50, 18.75, 75.00)),
    ("claude-opus-4-1", (15.00, 1.50, 18.75, 75.00)),
    ("claude-opus", (5.00, 0.50, 6.25, 25.00)),
    ("opus", (5.00, 0.50, 6.25, 25.00)),
    ("claude-sonnet", (3.00, 0.30, 3.75, 15.00)),
    ("sonnet", (3.00, 0.30, 3.75, 15.00)),
    ("claude-haiku", (1.00, 0.10, 1.25, 5.00)),
    ("haiku", (1.00, 0.10, 1.25, 5.00)),
    ("gemini-4-hydrogen", (0.30, 0.03, 0.30, 2.50)),
    ("hydrogen", (0.30, 0.03, 0.30, 2.50)),
    ("flash", (0.30, 0.03, 0.30, 2.50)),
    ("gemini-4-carbon", (1.25, 0.125, 1.25, 10.00)),
    ("carbon", (1.25, 0.125, 1.25, 10.00)),
    ("gemini-2.5-pro", (1.25, 0.125, 1.25, 10.00)),
    ("gemini-4-neon", (2.00, 0.20, 2.00, 12.00)),
    ("neon", (2.00, 0.20, 2.00, 12.00)),
    ("orchestrator", (2.00, 0.20, 2.00, 12.00)),
    ("gemini", (2.00, 0.20, 2.00, 12.00)),
)
DEFAULT_PRICING = (2.00, 0.20, 2.00, 12.00)


def format_tokens(value):
    """Format a token count identically to Claude Code's statusline.ps1 (1.2M / 45.3k / 812)."""
    v = float(value or 0)
    if v >= 1_000_000:
        return f"{v / 1_000_000:.1f}M"
    if v >= 1_000:
        return f"{v / 1_000:.1f}k"
    return f"{int(round(v))}"


def format_elapsed(seconds):
    """Format overall elapsed duration cleanly as '12s', '3m 45s', or '1h 04m 12s'."""
    try:
        total = max(0, int(float(seconds or 0)))
    except (TypeError, ValueError):
        total = 0
    if total < 60:
        return f"{total}s"
    if total < 3600:
        m, s = divmod(total, 60)
        return f"{m}m {s:02d}s"
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}h {m:02d}m {s:02d}s"


def _parse_ts(value):
    """Parse a positive Unix epoch timestamp float, or return None."""
    if value is None or value == "":
        return None
    try:
        ts = float(value)
        return ts if ts > 0 and ts == ts else None
    except (TypeError, ValueError):
        return None


def _read_json_dict(path):
    """Read a small JSON object from disk safely; return {} on any error."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _resolve_router_home():
    """Locate ROUTER_HOME fast without scanning directories."""
    env_home = os.environ.get("ROUTER_HOME", "").strip()
    if env_home:
        return Path(env_home)
    run_dir = os.environ.get("ROUTER_RUN_DIR", "").strip()
    if run_dir:
        try:
            cand = Path(run_dir).resolve().parent.parent
            if (cand / "state").is_dir():
                return cand
        except OSError:
            pass
    try:
        cand = Path(__file__).resolve().parent.parent
        if (cand / "state").is_dir():
            return cand
    except OSError:
        pass
    return None


def _clock_cache_path(prefix, key_str):
    cache_dir = Path(tempfile.gettempdir()) / "router-agy-statusline"
    key_hash = hashlib.sha256(key_str.encode("utf-8", errors="replace")).hexdigest()[:16]
    return cache_dir / f"{prefix}-{key_hash}.json"


def _resolve_worker_elapsed(payload, now):
    """Return (elapsed_seconds, frozen) for a worker CLI window.

    Anchors at the task's original `started` timestamp (never resets across turns, /compact,
    retries, resumes, or `agy add` follow-ups) and freezes at completion (`finished` in
    state/agy-tasks/<task>.json, or result.json / terminal DONE|FAILED final-report.json).
    """
    task_id = os.environ.get("ROUTER_TASK", "").strip()
    run_dir_str = os.environ.get("ROUTER_RUN_DIR", "").strip()
    run_dir = Path(run_dir_str) if run_dir_str else None
    router_home = _resolve_router_home()
    env_started = _parse_ts(os.environ.get("ROUTER_TASK_STARTED"))

    task_rec = {}
    if task_id and router_home:
        task_path = router_home / "state" / "agy-tasks" / f"{task_id}.json"
        if task_path.is_file():
            task_rec = _read_json_dict(task_path)

    run_meta = {}
    run_meta_path = (run_dir / "run.json") if run_dir else None
    if run_meta_path and run_meta_path.is_file():
        run_meta = _read_json_dict(run_meta_path)

    # Stable fallback cache key so start time never resets across turns or /compact
    if task_id:
        cache_key = f"task:{router_home or ''}:{task_id}"
    elif run_dir_str:
        cache_key = f"run:{run_dir_str}"
    else:
        cid = str(payload.get("conversation_id") or payload.get("session_id") or payload.get("transcript_path") or "").strip()
        cache_key = f"conv:{cid or resolve_project_dir(payload)}"
    cache_path = _clock_cache_path("worker-clock", cache_key)
    cached = _read_json_dict(cache_path)
    cached_started = _parse_ts(cached.get("started"))

    start_ts = _parse_ts(task_rec.get("started"))
    if start_ts is None:
        start_ts = env_started
    if start_ts is None:
        start_ts = _parse_ts(run_meta.get("started_ts"))
    if start_ts is None and cached_started is not None:
        start_ts = cached_started
    if start_ts is None and run_meta_path and run_meta_path.is_file():
        try:
            start_ts = _parse_ts(run_meta_path.stat().st_mtime)
        except OSError:
            start_ts = None
    if start_ts is None:
        start_ts = now

    if cached_started != start_ts:
        _atomic_write_json(cache_path, {"started": start_ts})

    # Determine completion timestamp (freeze on DONE/FAILED/ENDED/STOPPED; never freeze on NEEDS_INPUT/BLOCKED)
    end_ts = None
    t_state = str(task_rec.get("state") or "").strip().lower()
    t_status = str(task_rec.get("status") or "").strip().upper()
    t_fin = _parse_ts(task_rec.get("finished"))
    if t_fin is not None and (t_state != "running" or t_status == "STOPPED"):
        end_ts = t_fin
    elif run_dir:
        res_path = run_dir / "result.json"
        if res_path.is_file():
            res = _read_json_dict(res_path)
            res_status = str(res.get("status") or "").strip().upper()
            if not task_rec or t_state != "running" or res_status in ("SUCCESS", "ENDED", "STOPPED"):
                end_ts = _parse_ts(res.get("finished"))
                if end_ts is None:
                    try:
                        end_ts = _parse_ts(res_path.stat().st_mtime)
                    except OSError:
                        end_ts = None
        if end_ts is None:
            fin_path = run_dir / "final-report.json"
            if fin_path.is_file():
                fin = _read_json_dict(fin_path)
                if str(fin.get("state") or "").strip().upper() in ("DONE", "FAILED"):
                    end_ts = _parse_ts(fin.get("written"))
                    if end_ts is None:
                        try:
                            end_ts = _parse_ts(fin_path.stat().st_mtime)
                        except OSError:
                            end_ts = None

    if end_ts is not None:
        return max(0.0, end_ts - start_ts), True
    return max(0.0, now - start_ts), False


def _latest_overlapping_wave(finished_items):
    """Return (wave_start, wave_end, wave_ids) for the latest overlapping batch of finished tasks."""
    if not finished_items:
        return None
    latest = max(finished_items, key=lambda item: item[2])
    w_start, w_end = latest[1], latest[2]
    w_ids = {latest[0]}
    changed = True
    while changed:
        changed = False
        for tid, st, fin in finished_items:
            if tid not in w_ids and fin >= w_start and st <= w_end:
                w_ids.add(tid)
                if st < w_start:
                    w_start = st
                if fin > w_end:
                    w_end = fin
                changed = True
    return w_start, w_end, w_ids


def _scan_router_tasks(router_home, tracked_ids, cached_files, now):
    """Scan lightweight task metadata for the router window using mtime/size caching and bounded recent IDs."""
    active = []
    finished = []
    new_files = {}
    if not router_home:
        return active, finished, new_files

    tasks_dir = router_home / "state" / "agy-tasks"
    if tasks_dir.is_dir():
        entries = []
        try:
            with os.scandir(tasks_dir) as it:
                for ent in it:
                    name = ent.name
                    if not name.endswith(".json"):
                        continue
                    stem = name[:-5]
                    if not stem.isdigit():
                        continue
                    try:
                        st = ent.stat()
                    except OSError:
                        continue
                    entries.append((int(stem), name, ent.path, st.st_mtime_ns, st.st_size, st.st_mtime))
        except OSError:
            entries = []

        entries.sort(key=lambda x: x[0], reverse=True)
        selected = []
        seen_tids = set()
        for item in entries[:ROUTER_TASK_SCAN_LIMIT]:
            selected.append(item)
            seen_tids.add(item[0])
        if tracked_ids:
            for item in entries[ROUTER_TASK_SCAN_LIMIT:]:
                if item[0] in tracked_ids and item[0] not in seen_tids:
                    selected.append(item)
                    seen_tids.add(item[0])

        for tid, name, fpath, mtime_ns, size, mtime_s in selected:
            c = cached_files.get(name)
            if (isinstance(c, list) and len(c) == 5
                    and c[0] == mtime_ns and c[1] == size
                    and c[2] != "running" and tid not in tracked_ids):
                t_state, t_start, t_fin = c[2], c[3], c[4]
            else:
                rec = _read_json_dict(fpath)
                t_state = str(rec.get("state") or "").strip().lower()
                t_start = _parse_ts(rec.get("started"))
                t_fin = _parse_ts(rec.get("finished"))
                if t_state == "running" and t_start is None:
                    t_start = _parse_ts(mtime_s)
            new_files[name] = [mtime_ns, size, t_state, t_start, t_fin]
            if t_state == "running":
                if t_start is not None:
                    active.append((tid, t_start))
            elif t_start is not None and t_fin is not None:
                finished.append((tid, t_start, max(t_start, t_fin)))

    # Also honor any active legacy Claude workers in state/workers/*.json without scanning old closed history
    workers_dir = router_home / "state" / "workers"
    if workers_dir.is_dir():
        try:
            with os.scandir(workers_dir) as it:
                for ent in it:
                    name = ent.name
                    if not name.endswith(".json"):
                        continue
                    try:
                        st = ent.stat()
                    except OSError:
                        continue
                    if (now - st.st_mtime) > 86400 and f"w:{name}" not in cached_files:
                        continue
                    wrec = _read_json_dict(ent.path)
                    w_state = str(wrec.get("state") or "").strip().lower()
                    if w_state in ("working", "waiting", "spawning", "blocked") and (wrec.get("open_tasks") or wrec.get("window_work")):
                        w_start = _parse_ts(wrec.get("started")) or _parse_ts(st.st_mtime)
                        if w_start is not None:
                            active.append((f"w:{name}", w_start))
                            new_files[f"w:{name}"] = [st.st_mtime_ns, st.st_size, "running", w_start, None]
        except OSError:
            pass

    return active, finished, new_files


def _resolve_router_elapsed(payload, now):
    """Return (elapsed_seconds, frozen) for the router CLI window.

    Starts when active work begins (earliest active task start), never resets across turns,
    /compact, or while any task remains open, and freezes at max(finished) - start once
    0 open tasks remain.
    """
    router_home = _resolve_router_home()
    env_session_started = _parse_ts(os.environ.get("ROUTER_SESSION_STARTED"))
    pid_mtime = None
    if router_home:
        pid_file = router_home / "state" / "router.pid"
        if pid_file.is_file():
            try:
                pid_mtime = _parse_ts(pid_file.stat().st_mtime)
            except OSError:
                pid_mtime = None

    # Key router clock by router_home + session start (independent of conversation_id so /compact never resets)
    cache_key = f"router:{router_home or ''}:{os.environ.get('ROUTER_SESSION_STARTED', '')}"
    cache_path = _clock_cache_path("router-clock", cache_key)
    cached = _read_json_dict(cache_path)

    prev_active = bool(cached.get("active"))
    prev_start = _parse_ts(cached.get("started"))
    prev_end = _parse_ts(cached.get("finished"))
    prev_ids = set(cached.get("task_ids") or []) if isinstance(cached.get("task_ids"), list) else set()
    prev_files = cached.get("files") if isinstance(cached.get("files"), dict) else {}

    active, finished, new_files = _scan_router_tasks(router_home, prev_ids, prev_files, now)

    def _save_state(is_active, st_ts, fin_ts, ids):
        _atomic_write_json(cache_path, {
            "active": bool(is_active),
            "started": st_ts,
            "finished": fin_ts,
            "task_ids": sorted(ids, key=lambda x: str(x)),
            "files": new_files,
        })

    if active:
        active_ids = {tid for tid, _ in active}
        earliest_active = min(st for _, st in active)
        if prev_active and prev_start is not None:
            wave_start = min(prev_start, earliest_active)
            wave_ids = prev_ids | active_ids
        elif prev_start is not None and prev_end is not None and earliest_active <= prev_end:
            wave_start = min(prev_start, earliest_active)
            wave_ids = prev_ids | active_ids
        else:
            wave_start = earliest_active
            wave_ids = active_ids
        _save_state(True, wave_start, None, wave_ids)
        return max(0.0, now - wave_start), False

    if prev_active and prev_start is not None:
        fin_times = [f for tid, st, f in finished if tid in prev_ids or st >= prev_start - 1.0]
        wave_end = max(fin_times) if fin_times else now
        wave_end = max(wave_end, prev_start)
        _save_state(False, prev_start, wave_end, prev_ids)
        return max(0.0, wave_end - prev_start), True

    if prev_start is not None and prev_end is not None:
        # Check if a fast task wave started and completed entirely between statusline refreshes
        post = [(tid, st, f) for tid, st, f in finished if st > prev_end]
        if post:
            w_start, w_end, w_ids = _latest_overlapping_wave(post)
            _save_state(False, w_start, w_end, w_ids)
            return max(0.0, w_end - w_start), True
        same_fin = [f for tid, st, f in finished if tid in prev_ids]
        wave_end = max([prev_end] + same_fin)
        if wave_end != prev_end or new_files != prev_files:
            _save_state(False, prev_start, wave_end, prev_ids)
        return max(0.0, wave_end - prev_start), True

    # First refresh in this router session with 0 active tasks
    if env_session_started is not None:
        cand = [(tid, st, f) for tid, st, f in finished if st >= env_session_started - 1.0]
    elif pid_mtime is not None:
        cand = [(tid, st, f) for tid, st, f in finished if f >= pid_mtime]
    else:
        cand = finished

    if cand:
        w_start, w_end, w_ids = _latest_overlapping_wave(cand)
        _save_state(False, w_start, w_end, w_ids)
        return max(0.0, w_end - w_start), True

    # No tasks started yet in this session
    if not router_home and env_session_started is not None:
        return max(0.0, now - env_session_started), False
    if new_files != prev_files:
        _save_state(False, None, None, set())
    return 0.0, True


def resolve_elapsed_time(payload, now=None):
    """Resolve (elapsed_seconds, frozen) for the current agy CLI window (router or worker)."""
    cur = time.time() if now is None else float(now)
    role = os.environ.get("ROUTER_ROLE", "").strip().lower()
    if role == "router":
        return _resolve_router_elapsed(payload, cur)
    return _resolve_worker_elapsed(payload, cur)


def display_width(text):
    """Approximate terminal cell width of plain text (strips ANSI SGR escapes)."""
    plain = ANSI_RE.sub("", text)
    w = 0
    for ch in plain:
        if ch in ("\ufe0e", "\ufe0f", "\u200d") or unicodedata.combining(ch):
            continue
        w += 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
    return w


def model_pricing(model_id, turn_context=0):
    """Return (input, cache_read, cache_write, output) USD per 1M tokens for model_id."""
    key = str(model_id or "").strip().lower()
    rates = DEFAULT_PRICING
    for prefix, r in MODEL_PRICING:
        if prefix in key:
            rates = r
            break
    # Gemini Pro long-context tier (>200k prompt) doubles input/cache and raises output 1.5x.
    if turn_context > 200_000 and ("gemini-4-neon" in key or "gemini-4-carbon" in key or "gemini-2.5-pro" in key or "orchestrator" in key):
        return (rates[0] * 2.0, rates[1] * 2.0, rates[2] * 2.0, rates[3] * 1.5)
    return rates


def estimate_turn_cost(model_id, in_tok, cache_read, cache_write, out_tok):
    """Estimated USD cost for a single turn's token counts."""
    ctx = in_tok + cache_read + cache_write
    r_in, r_cr, r_cw, r_out = model_pricing(model_id, turn_context=ctx)
    return (in_tok * r_in + cache_read * r_cr + cache_write * r_cw + out_tok * r_out) / 1_000_000.0


def default_context_window_size(model_id, display_name=""):
    """Fallback context window size when agy does not send context_window.context_window_size."""
    combo = f"{model_id or ''} {display_name or ''}".lower()
    if "[1m]" in combo or "1m" in combo:
        return 1_000_000
    if "gemini" in combo or "orchestrator" in combo or "neon" in combo or "carbon" in combo or "hydrogen" in combo:
        return 1_000_000
    return 200_000


def format_model_and_effort(payload, log_model=""):
    """Resolve (display_name, effort_level, model_id) from payload, log, and env."""
    model_raw = payload.get("model")
    model_id = ""
    display_name = ""
    effort = ""

    if isinstance(model_raw, dict):
        model_id = str(model_raw.get("id") or model_raw.get("model_id") or "").strip()
        display_name = str(model_raw.get("display_name") or model_raw.get("name") or "").strip()
        effort = str(model_raw.get("effort") or model_raw.get("effort_level") or "").strip()
    elif isinstance(model_raw, str):
        model_id = model_raw.strip()

    if not model_id and log_model:
        model_id = str(log_model).strip()
    if not model_id:
        model_id = os.environ.get("ROUTER_MODEL", "").strip()

    eff_raw = payload.get("effort")
    if not effort:
        if isinstance(eff_raw, dict):
            effort = str(eff_raw.get("level") or eff_raw.get("effort") or "").strip()
        elif isinstance(eff_raw, str):
            effort = eff_raw.strip()

    # Split "(High)" / "(Medium)" / "(XHigh)" off display_name so we format as "Model · effort: high".
    if display_name:
        m = EFFORT_SUFFIX_RE.match(display_name)
        if m:
            display_name = m.group(1).strip()
            if not effort:
                effort = m.group(2).lower()

    # Derive display_name and effort from model_id when display_name or effort is missing.
    if model_id:
        base_id = model_id
        m_id = MODEL_EFFORT_ID_RE.match(model_id)
        if m_id:
            base_id = m_id.group(1)
            if not effort:
                effort = m_id.group(2).lower()
        if not display_name:
            display_name = MODEL_DISPLAY_NAMES.get(base_id.lower()) or MODEL_DISPLAY_NAMES.get(model_id.lower()) or ""
            if not display_name:
                # Humanize unknown IDs like "gemini-3.5-pro" -> "Gemini 3.5 Pro"
                clean = re.sub(r"\[[^\]]+\]", "", base_id).strip()
                parts = [p for p in re.split(r"[-_]+", clean) if p]
                # Re-join dotted version numbers like ["claude", "opus", "5", "5"] -> "Claude Opus 5.5"
                human = []
                i = 0
                while i < len(parts):
                    if i + 1 < len(parts) and parts[i].isdigit() and parts[i + 1].isdigit():
                        human.append(f"{parts[i]}.{parts[i + 1]}")
                        i += 2
                    else:
                        human.append(parts[i].capitalize())
                        i += 1
                display_name = " ".join(human) if human else model_id

    # Fallback: ~/.claude/settings.json modelSettings.<model_id>.effortLevel (matching statusline.ps1).
    if not effort and model_id:
        try:
            cset = Path.home() / ".claude" / "settings.json"
            if cset.is_file():
                data = json.loads(cset.read_text(encoding="utf-8", errors="replace"))
                ms = (data.get("modelSettings") or {}).get(model_id) or {}
                if ms.get("effortLevel"):
                    effort = str(ms["effortLevel"]).strip().lower()
        except Exception:
            pass

    return display_name, effort.lower() if effort else "", model_id


def resolve_project_dir(payload):
    """Resolve the active workspace directory (matching statusline.ps1 priority)."""
    ws = payload.get("workspace")
    if isinstance(ws, dict):
        for k in ("project_dir", "current_dir"):
            v = str(ws.get(k) or "").strip()
            if v:
                return v
    for v in (payload.get("cwd"), os.environ.get("ROUTER_CWD")):
        s = str(v or "").strip()
        if s:
            return s
    try:
        return os.getcwd()
    except OSError:
        return ""


def read_git_branch(project_dir, payload=None):
    """Return current git branch fast: payload.vcs.branch -> pure-Python .git/HEAD -> git subprocess."""
    if isinstance(payload, dict):
        vcs = payload.get("vcs")
        if isinstance(vcs, dict) and vcs.get("branch"):
            return str(vcs["branch"]).strip()
    if not project_dir:
        return ""
    try:
        cur = Path(project_dir).resolve()
        for candidate in (cur, *cur.parents):
            dot_git = candidate / ".git"
            head_path = None
            if dot_git.is_dir():
                head_path = dot_git / "HEAD"
            elif dot_git.is_file():
                first = dot_git.read_text(encoding="utf-8", errors="replace").strip()
                if first.lower().startswith("gitdir:"):
                    gd = Path(first.split(":", 1)[1].strip())
                    if not gd.is_absolute():
                        gd = (candidate / gd).resolve()
                    head_path = gd / "HEAD"
            if head_path and head_path.is_file():
                head = head_path.read_text(encoding="utf-8", errors="replace").strip()
                if head.startswith("ref: refs/heads/"):
                    return head[len("ref: refs/heads/"):].strip()
                if head.startswith("ref: "):
                    return head.rsplit("/", 1)[-1].strip()
                return ""  # detached HEAD (matches `git branch --show-current`)
    except Exception:
        pass
    try:
        res = subprocess.run(
            ["git", "-C", str(project_dir), "branch", "--show-current"],
            capture_output=True, text=True, timeout=1.0,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        pass
    return ""


def candidate_log_paths(payload):
    """Candidate jsonl logs containing usage records, best-first."""
    paths = []
    tp = payload.get("transcript_path")
    if isinstance(tp, str) and tp.strip():
        p = Path(tp.strip())
        if p.name == "transcript.jsonl":
            full = p.with_name("transcript_full.jsonl")
            if full not in paths:
                paths.append(full)
        if p not in paths:
            paths.append(p)
    cid = payload.get("conversation_id") or payload.get("session_id")
    if isinstance(cid, str) and cid.strip():
        agy_home = Path(os.environ.get("ROUTER_AGY_HOME") or Path.home() / ".gemini" / "antigravity-cli")
        logs_dir = agy_home / "brain" / cid.strip() / ".system_generated" / "logs"
        for name in ("transcript_full.jsonl", "transcript.jsonl"):
            p = logs_dir / name
            if p not in paths:
                paths.append(p)
    run_dir = os.environ.get("ROUTER_RUN_DIR", "").strip()
    if run_dir:
        ev = Path(run_dir) / "events.jsonl"
        if ev not in paths:
            paths.append(ev)
    return paths


def extract_usage_record(obj):
    """Extract (dedupe_key, model, in_tok, cache_read, cache_write, out_tok) from a jsonl object, or None."""
    if not isinstance(obj, dict):
        return None
    if obj.get("event") == "agy_log":
        obj = obj.get("entry") or {}
        if not isinstance(obj, dict):
            return None

    typ = obj.get("type")
    if typ == "PLANNER_RESPONSE":
        usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else {}
        in_tok = int(obj.get("input_tokens") or usage.get("input_tokens") or 0)
        cr_tok = int(
            obj.get("cache_read_tokens")
            or obj.get("cache_read_input_tokens")
            or usage.get("cache_read_tokens")
            or usage.get("cache_read_input_tokens")
            or 0
        )
        cw_tok = int(
            obj.get("cache_write_tokens")
            or obj.get("cache_creation_input_tokens")
            or usage.get("cache_write_tokens")
            or usage.get("cache_creation_input_tokens")
            or 0
        )
        out_tok = int(obj.get("output_tokens") or usage.get("output_tokens") or 0)
        if in_tok + cr_tok + cw_tok + out_tok <= 0:
            return None
        step_idx = obj.get("step_index")
        key = f"step:{step_idx}" if step_idx is not None else ""
        model = str(obj.get("model") or "").strip()
        return (key, model, in_tok, cr_tok, cw_tok, out_tok)

    if typ == "assistant":
        msg = obj.get("message") if isinstance(obj.get("message"), dict) else obj
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else obj.get("usage")
        if not isinstance(usage, dict):
            return None
        in_tok = int(usage.get("input_tokens") or 0)
        cw_tok = int(usage.get("cache_creation_input_tokens") or usage.get("cache_write_tokens") or 0)
        cr_tok = int(usage.get("cache_read_input_tokens") or usage.get("cache_read_tokens") or 0)
        out_tok = int(usage.get("output_tokens") or 0)
        if in_tok + cr_tok + cw_tok + out_tok <= 0:
            return None
        msg_id = str(msg.get("id") or obj.get("id") or "").strip()
        key = f"msg:{msg_id}" if msg_id else ""
        model = str(msg.get("model") or obj.get("model") or "").strip()
        return (key, model, in_tok, cr_tok, cw_tok, out_tok)

    return None


def _atomic_write_json(path, data):
    """Atomically write JSON via a pid-scoped temp file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def read_incremental_usage(path, fallback_model=""):
    """Incrementally parse token usage + cost from a jsonl log with byte-offset caching."""
    empty = {
        "input": 0, "cache_read": 0, "cache_write": 0, "output": 0,
        "context": 0, "cost_usd": 0.0, "model": "", "turns": 0,
    }
    try:
        st = os.stat(path)
    except OSError:
        return empty

    cache_dir = Path(tempfile.gettempdir()) / "router-agy-statusline"
    key_hash = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:16]
    cache_path = cache_dir / f"usage-{key_hash}.json"
    cached = {}
    try:
        cached = json.loads(cache_path.read_text(encoding="utf-8"))
        if not isinstance(cached, dict):
            cached = {}
    except Exception:
        cached = {}

    if (cached.get("path") == str(path)
            and cached.get("mtime_ns") == st.st_mtime_ns
            and cached.get("size") == st.st_size
            and isinstance(cached.get("seen"), dict)):
        return {
            "input": int(cached.get("input") or 0),
            "cache_read": int(cached.get("cache_read") or 0),
            "cache_write": int(cached.get("cache_write") or 0),
            "output": int(cached.get("output") or 0),
            "context": int(cached.get("context") or 0),
            "cost_usd": float(cached.get("cost_usd") or 0.0),
            "model": str(cached.get("model") or ""),
            "turns": len(cached.get("seen") or {}),
        }

    same_file = cached.get("path") == str(path) and st.st_size >= int(cached.get("pos") or 0)
    pos = int(cached.get("pos") or 0) if same_file else 0
    seen = dict(cached.get("seen") or {}) if (same_file and pos > 0 and isinstance(cached.get("seen"), dict)) else {}
    last_model = str(cached.get("model") or "") if (same_file and pos > 0) else ""
    last_context = int(cached.get("context") or 0) if (same_file and pos > 0) else 0
    seq = int(cached.get("seq") or 0) if (same_file and pos > 0) else 0

    try:
        with open(path, "rb") as f:
            f.seek(pos)
            raw = f.read()
    except OSError:
        raw = b""

    new_pos = pos
    if raw:
        last_nl = raw.rfind(b"\n")
        if last_nl >= 0:
            new_pos = pos + last_nl + 1
            text = raw[:last_nl + 1].decode("utf-8", errors="replace")
            for line in text.splitlines():
                if '"PLANNER_RESPONSE"' not in line and '"usage"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                rec = extract_usage_record(obj)
                if not rec:
                    continue
                rec_key, model, in_tok, cr_tok, cw_tok, out_tok = rec
                if not rec_key:
                    seq += 1
                    rec_key = f"seq:{seq}"
                eff_model = model or last_model or fallback_model
                if model:
                    last_model = model
                # Claude Code writes multiple lines for the same msg_* id; keep the first or higher-token update.
                prev = seen.get(rec_key)
                if prev is not None and rec_key.startswith("msg:"):
                    # Keep whichever record has >= tokens (statusline.ps1 keeps first; max avoids undercounting streaming)
                    if (in_tok + cr_tok + cw_tok + out_tok) <= (prev[0] + prev[1] + prev[2] + prev[3]):
                        continue
                cost = estimate_turn_cost(eff_model, in_tok, cr_tok, cw_tok, out_tok)
                seen[rec_key] = [in_tok, cr_tok, cw_tok, out_tok, round(cost, 8)]
                last_context = in_tok + cr_tok + cw_tok

    tot_in = sum(int(v[0]) for v in seen.values())
    tot_cr = sum(int(v[1]) for v in seen.values())
    tot_cw = sum(int(v[2]) for v in seen.values())
    tot_out = sum(int(v[3]) for v in seen.values())
    tot_cost = sum(float(v[4]) for v in seen.values())

    _atomic_write_json(cache_path, {
        "path": str(path), "mtime_ns": st.st_mtime_ns, "size": st.st_size, "pos": new_pos,
        "input": tot_in, "cache_read": tot_cr, "cache_write": tot_cw, "output": tot_out,
        "context": last_context, "cost_usd": round(tot_cost, 6), "model": last_model,
        "seq": seq, "seen": seen,
    })
    return {
        "input": tot_in, "cache_read": tot_cr, "cache_write": tot_cw, "output": tot_out,
        "context": last_context, "cost_usd": tot_cost, "model": last_model, "turns": len(seen),
    }


def format_context_bar(ctx_used, ctx_size, ctx_pct=None):
    """Format the 10-block colored context-window bar matching statusline.ps1."""
    if ctx_size <= 0:
        return ""
    if ctx_pct is None:
        ctx_pct = (100.0 * ctx_used / ctx_size) if ctx_used > 0 else 0.0
    pct = max(0, min(100, int(round(float(ctx_pct)))))
    filled = max(0, min(10, int(pct / 10.0 + 0.5)))
    bar = (BLOCK_FULL * filled) + (BLOCK_EMPTY * (10 - filled))
    if pct >= 80:
        color = RED
    elif pct >= 50:
        color = YELLOW
    else:
        color = GREEN
    return f"{color}ctx {bar} {pct}%{RESET} {DIM}{format_tokens(ctx_used)}/{format_tokens(ctx_size)}{RESET}"


def _shorten_path(path_str):
    """Shorten home directory prefix to ~ when fitting narrow terminals."""
    if not path_str:
        return ""
    try:
        home = str(Path.home())
        if path_str.startswith(home):
            return "~" + path_str[len(home):]
    except Exception:
        pass
    return path_str


def render_statusline(payload, now=None):
    """Render the single-line Claude Code-style status bar for agy."""
    if not isinstance(payload, dict):
        payload = {}

    # 1. Incremental usage from agy's live conversation log
    hint_model = ""
    if isinstance(payload.get("model"), dict):
        hint_model = str(payload["model"].get("id") or "")
    elif isinstance(payload.get("model"), str):
        hint_model = payload["model"]
    hint_model = hint_model or os.environ.get("ROUTER_MODEL", "")

    usage = {
        "input": 0, "cache_read": 0, "cache_write": 0, "output": 0,
        "context": 0, "cost_usd": 0.0, "model": "", "turns": 0,
    }
    for p in candidate_log_paths(payload):
        if p.is_file():
            u = read_incremental_usage(p, fallback_model=hint_model)
            usage = u
            if u["turns"] > 0 or u["model"]:
                break

    # 2. Model name & effort
    model_name, effort, model_id = format_model_and_effort(payload, log_model=usage.get("model", ""))
    model_text = ""
    if model_name:
        model_text = f"{BOLD}{model_name}{RESET}"
    if effort:
        if model_text:
            model_text += f" {DIM}{MIDDOT} effort: {effort}{RESET}"
        else:
            model_text = f"{DIM}effort: {effort}{RESET}"

    # 3. Project folder name, path, and git branch
    project_dir = resolve_project_dir(payload)
    folder_name = Path(project_dir).name if project_dir else ""
    if not folder_name:
        folder_name = project_dir
    branch = read_git_branch(project_dir, payload=payload)

    # 4. Context window (prefer agy's context_window payload, fall back to latest turn from log)
    cw = payload.get("context_window") if isinstance(payload.get("context_window"), dict) else {}
    ctx_size = float(cw.get("context_window_size") or 0)
    ctx_used = 0.0
    cur = cw.get("current_usage") if isinstance(cw.get("current_usage"), dict) else {}
    if cur:
        ctx_used = (
            float(cur.get("input_tokens") or 0)
            + float(cur.get("cache_creation_input_tokens") or cur.get("cache_write_tokens") or 0)
            + float(cur.get("cache_read_input_tokens") or cur.get("cache_read_tokens") or 0)
        )
    if ctx_used <= 0:
        ctx_used = float(usage.get("context") or 0)
    if ctx_size <= 0:
        ctx_size = float(default_context_window_size(model_id, model_name))
    ctx_pct = cw.get("used_percentage")
    if ctx_pct is not None:
        try:
            ctx_pct = float(ctx_pct)
        except (TypeError, ValueError):
            ctx_pct = None
    if ctx_pct is None or (ctx_pct == 0 and ctx_used > 0):
        ctx_pct = round(100.0 * ctx_used / ctx_size) if ctx_used > 0 else 0.0
    ctx_text = format_context_bar(ctx_used, ctx_size, ctx_pct)

    # 5. Cumulative tokens in / out (reconcile log totals with payload totals)
    log_total_in = int(usage["input"]) + int(usage["cache_read"]) + int(usage["cache_write"])
    log_total_out = int(usage["output"])
    payload_total_in = int(cw.get("total_input_tokens") or 0)
    payload_total_out = int(cw.get("total_output_tokens") or 0)
    total_in = max(log_total_in, payload_total_in)
    total_out = max(log_total_out, payload_total_out)
    token_text = ""
    if total_in > 0 or total_out > 0:
        token_text = f"{DIM}in {format_tokens(total_in)} out {format_tokens(total_out)}{RESET}"

    # 6. Running estimated cost ($0.00)
    cost_usd = None
    cost_obj = payload.get("cost") if isinstance(payload.get("cost"), dict) else {}
    for ck in ("total_cost_usd", "total_usd", "estimated_cost_usd"):
        if cost_obj.get(ck) is not None:
            try:
                val = float(cost_obj[ck])
                if val > 0 or (total_in == 0 and total_out == 0):
                    cost_usd = val
                    break
            except (TypeError, ValueError):
                pass
    if cost_usd is None or (cost_usd == 0.0 and (total_in > 0 or total_out > 0)):
        if usage.get("cost_usd", 0.0) > 0:
            cost_usd = float(usage["cost_usd"])
        elif total_in > 0 or total_out > 0:
            cost_usd = estimate_turn_cost(model_id or model_name, total_in, 0, 0, total_out)
        else:
            cost_usd = 0.0
    cost_text = f"{YELLOW}${cost_usd:.2f}{RESET}"

    # 7. Overall elapsed time (starts when task/work begins, never resets mid-work, freezes on completion)
    elapsed_sec, _elapsed_frozen = resolve_elapsed_time(payload, now=now)
    elapsed_text = f"{CYAN}{STOPWATCH} {format_elapsed(elapsed_sec)}{RESET}"

    def assemble(path_variant):
        parts = []
        if model_text:
            parts.append(model_text)
        loc = f"{BOLD}{CYAN}{folder_name}{RESET}" if folder_name else ""
        if path_variant and path_variant != folder_name:
            loc = f"{loc} {DIM}{path_variant}{RESET}" if loc else f"{DIM}{path_variant}{RESET}"
        if branch:
            loc = f"{loc} {DIM}({branch}){RESET}" if loc else f"{DIM}({branch}){RESET}"
        if loc:
            parts.append(loc)
        if ctx_text:
            parts.append(ctx_text)
        if token_text:
            parts.append(token_text)
        if cost_text:
            parts.append(cost_text)
        if elapsed_text:
            parts.append(elapsed_text)
        return "  ".join(parts)

    line = assemble(project_dir)
    width = payload.get("terminal_width")
    if width:
        try:
            max_cols = max(40, int(width) - 2)
        except (TypeError, ValueError):
            max_cols = 0
        if max_cols and display_width(line) > max_cols:
            short_line = assemble(_shorten_path(project_dir))
            if display_width(short_line) <= max_cols:
                line = short_line
            else:
                line = assemble("")
    return line


def run_base_statusline(cmd, raw_stdin):
    """Run an optional custom operator statusLine command, skipping self/duplicate statuslines."""
    if not cmd:
        return ""
    low = cmd.lower().replace("\\", "/")
    if any(skip in low for skip in ("agy_statusline.py", "agy-statusline.py", "statusline.ps1", "statusline.sh")):
        return ""
    try:
        import shlex
        argv = shlex.split(cmd)
        if not argv:
            return ""
        res = subprocess.run(
            argv, shell=False, input=raw_stdin, capture_output=True, timeout=2.5,
        )
        return res.stdout.decode("utf-8", errors="replace").rstrip("\r\n")
    except Exception:
        return ""


def main():
    raw = sys.stdin.buffer.read()
    try:
        payload = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    out_lines = []
    line = render_statusline(payload)
    if line:
        out_lines.append(line)

    base_out = run_base_statusline(os.environ.get("ROUTER_BASE_STATUSLINE", "").strip(), raw)
    if base_out:
        out_lines.append(base_out)

    if out_lines:
        sys.stdout.write("\n".join(out_lines) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
