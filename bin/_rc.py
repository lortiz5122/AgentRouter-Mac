"""routerctl entry shim with fast daemon IPC:
1. For pure read-only CLI commands (`status`, `queue`, `projects`, `texts`, `away`, `results`, `learnings`)
   when the background daemon IPC listener (`state/daemon-ipc.json`) is live and matches `routerctl.py`'s
   mtime, forward the request over localhost TCP so the call finishes in ~40-65 ms without importing
   the full routerctl module.
2. For all other commands — or on any IPC miss/timeout/error — import routerctl from cached bytecode
   (`__pycache__`) and run `routerctl.main()`."""
import json
import os
import shutil
import socket
import sys
from pathlib import Path

_IPC_SIMPLE = frozenset({"status", "queue", "projects", "texts", "away"})


def _ipc_allowed(argv):
    if not argv or os.environ.get("ROUTER_NO_IPC") == "1":
        return False
    cmd = argv[0]
    rest = argv[1:]
    if any(a in ("-h", "--help") for a in rest):
        return False
    if cmd in _IPC_SIMPLE:
        return len(rest) == 0
    if cmd == "results":
        return not any(a in ("--watch", "--tab") or a.startswith("--parent") for a in rest)
    if cmd == "learnings":
        return True
    return False


def _try_daemon_ipc(bin_dir, argv):
    if not _ipc_allowed(argv):
        return None
    ipc_file = bin_dir.parent / "state" / "daemon-ipc.json"
    rc_file = bin_dir / "routerctl.py"
    try:
        info = json.loads(ipc_file.read_text(encoding="utf-8"))
        port = int(info.get("port") or 0)
        token = str(info.get("token") or "")
        if not port or not token:
            return None
        if info.get("mtime") and rc_file.stat().st_mtime_ns != int(info["mtime"]):
            return None
        sz = shutil.get_terminal_size((100, 30))
        payload = json.dumps({"token": token, "argv": argv, "cols": sz.columns, "lines": sz.lines}).encode("utf-8") + b"\n"
        with socket.create_connection(("127.0.0.1", port), timeout=0.35) as sock:
            sock.settimeout(2.5)
            sock.sendall(payload)
            chunks = []
            while True:
                buf = sock.recv(65536)
                if not buf:
                    break
                chunks.append(buf)
                if b"\n" in buf:
                    break
        resp = json.loads(b"".join(chunks).decode("utf-8", errors="replace"))
        if not isinstance(resp, dict) or not resp.get("ok"):
            return None
        if resp.get("stdout"):
            sys.stdout.write(resp["stdout"])
            sys.stdout.flush()
        if resp.get("stderr"):
            sys.stderr.write(resp["stderr"])
            sys.stderr.flush()
        return int(resp.get("rc", 0))
    except Exception:
        return None


_bin_dir = Path(__file__).resolve().parent
_ipc_rc = _try_daemon_ipc(_bin_dir, sys.argv[1:])
if _ipc_rc is not None:
    sys.exit(_ipc_rc)

sys.path.insert(0, str(_bin_dir))
import routerctl  # noqa: E402

sys.argv[0] = str(_bin_dir / "routerctl.py")
routerctl.main()
