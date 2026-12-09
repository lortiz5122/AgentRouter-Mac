#!/usr/bin/env python3
"""Controlled browser opener for worker windows ($BROWSER, set by the worker's launcher).
signin_hook.py inspects commands and scripts; this catches libraries (such as Python's webbrowser, MSAL,
Azure CLI, gcloud, or gh) that open sign-in pages directly. A sign-in page opens only when the worker has
run `routerctl signin` in the last 30 minutes, so the operator is informed what it is for and which account
to use; it opens in the background in the browser named by `signin --browser` (or the system default).
Before that, nothing opens: the calling process is stopped and the attempt is logged. Always exits 0 so
webbrowser does not fall back to opening the default browser directly."""
import os
import re
import signal
import subprocess
import sys
import time
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from signin_hook import PAGES, SIGNIN, SIGNIN_FRESH  # noqa: E402

# Sign-in pages beyond the hosts the hook knows: any OAuth authorize or device-login page.
OAUTH = r"(/oauth2?/(v2\.0/)?(authorize|devicecode)|/devicelogin|/login/oauth/authorize|/o/oauth2/)"


def _safe_http_url(url):
    """Allow only http/https URLs (rejects flag injection or file:/javascript: schemes)."""
    try:
        parsed = urllib.parse.urlparse(str(url or "").strip())
    except ValueError:
        return ""
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        return ""
    return str(url).strip()


def _safe_app_name(browser):
    name = re.sub(r"[^A-Za-z0-9 ._-]", "", str(browser or "").strip())
    if not name or name.startswith("-"):
        return ""
    return "Google Chrome" if name.lower() == "chrome" else name


def main(argv):
    raw_url = argv[1] if len(argv) > 1 else ""
    url = _safe_http_url(raw_url)
    if not url:
        return 0
    worker = os.environ.get("ROUTER_WORKER", "")
    browser = ""
    if worker and (re.search(PAGES, url, re.I) or re.search(OAUTH, url, re.I)):
        ok = os.path.join(SIGNIN, f"{worker}.ok")
        try:
            fresh = time.time() - os.path.getmtime(ok) < SIGNIN_FRESH
            with open(ok, encoding="utf-8") as f:
                browser = f.read().strip()
        except OSError:
            fresh = False
        if not fresh:
            routerctl = os.path.join(os.path.dirname(os.path.abspath(__file__)), "routerctl.py")
            print(f"Held back: a sign-in page was about to open ({url[:80]}...), and the operator has not been told "
                  f"what it is for or which account to use. Nothing was opened, and the program that opened it was "
                  f"stopped. Run `python3 {routerctl} signin --worker {worker} --task <task number> --site \"<service "
                  f"or site>\" --account \"<account to use>\" --why \"<what it is needed for>\" --url <the sign-in "
                  f"URL>`, then start the sign-in again.",
                  file=sys.stderr, flush=True)
            try:
                os.makedirs(SIGNIN, exist_ok=True)
                with open(os.path.join(SIGNIN, "browser-held.log"), "a", encoding="utf-8") as f:
                    f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {worker} {url[:200]}\n")
            except OSError:
                pass
            if os.getppid() > 1 and not os.environ.get("ROUTER_BROWSER_NOKILL"):
                os.kill(os.getppid(), signal.SIGTERM)
            return 0
    if os.environ.get("ROUTER_QUIET") == "1":  # selftest: say what would open, open nothing
        print(f"OPEN {browser or 'default'} {url}", flush=True)
        return 0
    # macOS -g: open in the background so it never takes the operator's focus
    open_app = _safe_app_name(browser)
    cmd = ["open", "-g"] + (["-a", open_app] if open_app else []) + [url]
    subprocess.run(cmd, check=False)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv))
    except Exception:  # noqa: BLE001
        sys.exit(0)
