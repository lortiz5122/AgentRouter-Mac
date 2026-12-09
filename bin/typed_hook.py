#!/usr/bin/env python3
"""PostToolUse hook for worker windows. Words the operator types in a worker's window while it works
reach the model at its next step; after each tool call this hands any unread typed words back to the model
with instructions to answer them immediately. Kept separate from routerctl.py and stdlib-only for low
overhead. Any error exits silently so it never disturbs the worker."""
import json
import os
import sys

STATE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "state", "typed")
FIRST_READ = 2_000_000  # bytes read back from the end the first time a transcript is seen


def est(stamp):
    try:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        t = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        return t.astimezone(ZoneInfo("America/New_York")).strftime("%H:%M %Z")
    except Exception:
        return "just now"


def typed_since(path, worker):
    """The operator's words enqueued in the window (typed while a turn ran) since this hook last read the
    transcript, as [(timestamp, words)]. A turn that ended since clears them: they became the next turn's prompt."""
    size = os.path.getsize(path)
    mark = os.path.join(STATE, worker)
    try:
        with open(mark, encoding="utf-8") as f:
            seen, offset = f.read().split("\n")[:2]
        offset = int(offset)
    except (OSError, ValueError):
        seen, offset = "", -1
    if seen != path or not 0 <= offset <= size:
        offset = max(0, size - FIRST_READ)
    with open(path, "rb") as f:
        f.seek(offset)
        chunk = f.read(size - offset)
    end = chunk.rfind(b"\n") + 1  # whole lines only; a line still being written is read next time
    words = []
    for line in chunk[:end].split(b"\n"):
        if b'"queue-operation"' not in line and b'"turn_duration"' not in line:
            continue
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if r.get("type") == "system" and r.get("subtype") == "turn_duration":
            words = []
        elif r.get("type") == "queue-operation" and r.get("operation") == "enqueue":
            text = str(r.get("content") or "").strip()
            # not a router message, a background job notice, a slash or shell command, or the launch prompt
            if text and not text.startswith(("<", "/", "!", "Start the ASSIGNED TASK")):
                words.append((r.get("timestamp"), text))
    os.makedirs(STATE, exist_ok=True)
    with open(mark, "w", encoding="utf-8") as f:
        f.write(f"{path}\n{offset + end}\n")
    return words


def main():
    worker = os.environ.get("ROUTER_WORKER")
    if not worker:
        return
    data = json.load(sys.stdin)
    path = str(data.get("transcript_path") or "")
    if not path or not os.path.exists(path):
        return
    words = typed_since(path, worker)
    if not words:
        return
    said = "; ".join(f'at {est(t)}: "{w[:500]}"' for t, w in words)
    print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": (
        f"The operator typed in your window while you were working ({said}). Answer them now, before any other "
        f"step: a direct answer to a question (where you are, what is left, whether you are stuck), or one line on "
        f"how you will apply a correction or a new instruction. If your window shows only the last message of each "
        f"turn, start `sleep 5` with run_in_background, then end your turn with the answer as its final message. "
        f"The finished sleep wakes you within seconds; then carry on with your task where you left it. Do not leave "
        f"the answer for your report.")}}))


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
