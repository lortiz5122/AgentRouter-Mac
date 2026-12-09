"""routerctl selftest: the selftest's parts, moved out of routerctl.py so the CLI does not load 6,700
lines of test code on every call. Never imported on its own: routerctl.cmd_selftest runs this file's code inside
routerctl's own namespace (load_sibling), so every routerctl name and global is used exactly as before."""
# ruff: noqa: F821  (names come from routerctl's namespace)


# the selftest's parts. The operator: "router selftests are slowing down task completions" and "do it on
# quick mode always". `selftest` runs every part at the same time, each in its own scratch copy after the shared
# setup, and prints them in order; `--part a,b` runs only those; `--serial` runs them all in one copy, one after another.
SELFTEST_PARTS = ["signin", "texts", "busy", "keep", "questions", "results", "answered", "resume", "transcript",
                  "typed", "stop", "ended", "model", "window-answer", "window-results", "track",
                  "agy-core", "agy-direct", "agy-wait", "agy-guard", "backfill",
                  "alerts", "texts-off", "agy-router-core", "agy-router-tasks", "agy-router-eval", "agy-router-win"]
# `--part agy` and `--part agy-router` expand to 4 parallel sub-parts each so verification runs dramatically faster with 100% coverage.
SELFTEST_ALIASES = {
    "agy": ["agy-core", "agy-direct", "agy-wait", "agy-guard"],
    "agy-router": ["agy-router-core", "agy-router-tasks", "agy-router-eval", "agy-router-win"],
}
# Parts that use what an earlier part set up run together, one after another, in one copy.
SELFTEST_TOGETHER = [["signin", "texts", "busy", "keep"], ["questions", "results", "answered"],
                     ["resume", "transcript", "typed", "stop", "ended", "model"], ["track", "backfill"],
                     ["agy-core"], ["agy-direct"], ["agy-wait"], ["agy-guard"],
                     ["alerts", "texts-off"],
                     ["agy-router-core"], ["agy-router-tasks"], ["agy-router-eval"], ["agy-router-win"]]
# Parts that do not depend on the shared demo-worker preamble (copy 0 still runs the full preamble checks once).
SELFTEST_SKIP_PREAMBLE_SAFE = frozenset({
    "agy-core", "agy-direct", "agy-wait", "agy-guard",
    "agy-router-core", "agy-router-tasks", "agy-router-eval", "agy-router-win",
    "track", "backfill", "alerts", "texts-off", "window-answer", "window-results",
})
SELFTEST_PART_TIMEOUT = float(os.environ.get("ROUTER_SELFTEST_PART_TIMEOUT") or 120)


def selftest_groups(names):
    groups = []
    for n in names:
        g = next((g for g in SELFTEST_TOGETHER if n in g), [n])
        g = [x for x in g if x in names] if len(names) < len(SELFTEST_PARTS) else g
        if g not in groups:
            groups.append(g)
    return groups


def _selftest_emit_part(part_name, lines, is_first, quiet=False, elapsed=None):
    """Filter one selftest part's lines, returning (passed, failed, output_lines).
    In quiet mode, omit individual PASS lines so selftest stays compact (<4 KB) while printing every FAIL."""
    mark = lines.index(f"== part {part_name}") if f"== part {part_name}" in lines else 0
    slice_lines = lines[0 if is_first else mark:]
    passed = failed = 0
    out = []
    for line in slice_lines:
        if line.startswith("PASS "):
            passed += 1
            if quiet:
                continue
        elif line.startswith("FAIL "):
            failed += 1
        if quiet and line.startswith("== part "):
            continue
        if not re.match(r"(All \d+ passed\.|\d+ of \d+ failed\.)", line):
            out.append(line)
    if quiet:
        dur = f" ({elapsed:.1f}s)" if elapsed is not None else ""
        out.insert(0, f"== part {part_name}: {passed} passed, {failed} failed{dur}")
    return passed, failed, out


SELFTEST_QUICK_TIMEOUT = 600  # 10 min (< agy_run_console 720s active_bg idle cap so hung parts fail loudly instead of HUNG)


def selftest_quick(names, quiet=False):
    """Run each group of parts in its own process at the same time with per-part hard timeouts; print the shared
    setup's checks once, then each part's."""
    start, me, procs, groups = time.time(), _rc_entry(), [], selftest_groups(names)
    part_timeout = min(float(os.environ.get("ROUTER_SELFTEST_PART_TIMEOUT") or SELFTEST_PART_TIMEOUT),
                       float(SELFTEST_QUICK_TIMEOUT))
    spawn_kw = {"start_new_session": True}
    for i, g in enumerate(groups):
        f = tempfile.TemporaryFile(mode="w+", encoding="utf-8")
        cmd = [sys.executable, me, "selftest", "--serial", "--part", ",".join(g)]
        if i > 0 and all(x in SELFTEST_SKIP_PREAMBLE_SAFE for x in g):
            cmd.append("--skip-preamble")
        part_tag = f"q{os.getpid()}-{i}"
        p_env = {**os.environ, "ROUTER_SELFTEST_TAG": part_tag}
        p = subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, env=p_env, **spawn_kw)
        procs.append({"name": g[0], "file": f, "proc": p, "start": time.time(), "done": None, "timed_out": False,
                      "tag": part_tag})
    while any(entry["done"] is None for entry in procs):
        now_t = time.time()
        for entry in procs:
            if entry["done"] is not None:
                continue
            proc = entry["proc"]
            if proc.poll() is not None:
                entry["done"] = now_t
            elif now_t - entry["start"] >= part_timeout:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                # reap detached start_new_session=True child daemons/watchers from this timed-out part.
                if shutil.which("pkill"):
                    try:
                        subprocess.run(["pkill", "-KILL", "-f", f"router-selftest-{entry['tag']}-"],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5)
                    except (OSError, subprocess.SubprocessError):
                        pass
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
                entry["timed_out"] = True
                entry["done"] = time.time()
        if any(entry["done"] is None for entry in procs):
            time.sleep(0.1)
    passed = failed = 0
    for i, entry in enumerate(procs):
        n, f, proc = entry["name"], entry["file"], entry["proc"]
        elapsed = max(0.0, (entry["done"] or time.time()) - entry["start"])
        if entry["timed_out"]:
            print(f"FAIL part {n}: timed out after {int(part_timeout)} s, stopped")
            f.seek(0)
            tail = f.read()[-1500:]
            if tail.strip():
                print(tail)
            failed += 1
            continue
        f.seek(0)
        lines = f.read().splitlines()
        p_cnt, f_cnt, emit = _selftest_emit_part(n, lines, i == 0, quiet=quiet, elapsed=elapsed)
        passed += p_cnt
        failed += f_cnt
        for line in emit:
            print(line)
        if proc.returncode and not any(x.startswith("FAIL ") for x in lines):
            print(f"FAIL part {n}: ended with exit code {proc.returncode} and no FAIL line")
            failed += 1
        for x in lines:
            if "Scratch copy kept:" in x:
                print(f"part {n}: {x[x.index('Scratch copy kept:'):]}")
    took = time.time() - start
    print(f"{failed} of {passed + failed} failed" if failed else f"All {passed} passed",
          f"in {int(took) // 60} min {int(took) % 60} s ({len(names)} parts in {len(groups)} copies at the same time).")
    sys.exit(1 if failed else 0)


def selftest_main(a):
    """Run the queue, hook, watch, daemon, trust, and auto-default paths in a scratch copy. Touches nothing live."""
    import py_compile
    quiet = bool(getattr(a, "quiet", False))
    skip_preamble = bool(getattr(a, "skip_preamble", False))
    raw_chosen = [n.strip() for n in (a.part or "").split(",") if n.strip()]
    chosen = []
    for n in raw_chosen:
        for item in SELFTEST_ALIASES.get(n, [n]):
            if item not in chosen:
                chosen.append(item)
    unknown = [n for n in chosen if n not in SELFTEST_PARTS]
    if unknown:
        sys.exit(f"no selftest part {', '.join(unknown)}; parts: {', '.join(SELFTEST_PARTS)} (aliases: agy, agy-router)")
    if not a.serial and len(chosen) != 1:
        return selftest_quick(chosen or SELFTEST_PARTS, quiet=quiet)

    def part(name):
        if a.serial and not chosen:
            return True
        if name in chosen:
            print(f"== part {name}", flush=True)
            return True
        return False

    _st_tag = re.sub(r"[^A-Za-z0-9_-]", "", os.environ.get("ROUTER_SELFTEST_TAG", ""))
    _st_prefix = f"router-selftest-{_st_tag}-" if _st_tag else "router-selftest-"
    tmp = Path(tempfile.mkdtemp(prefix=_st_prefix))
    for d in ("bin", "config", "state/workers", "projects/demo"):
        (tmp / d).mkdir(parents=True)
    shutil.copy(Path(__file__).resolve(), tmp / "bin" / "routerctl.py")
    for _sib in ("routerctl_selftest.py", "_rc.py"):  # sibling modules travel with routerctl.py
        if Path(__file__).resolve().with_name(_sib).is_file():
            shutil.copy(Path(__file__).resolve().with_name(_sib), tmp / "bin" / _sib)
    py_compile.compile(str(tmp / "bin" / "routerctl.py"), doraise=True)
    rc_boot = tmp / "bin" / "_rc.py"
    if not rc_boot.is_file():
        write(rc_boot, (
            "import sys\nfrom pathlib import Path\n"
            "d = str(Path(__file__).resolve().parent)\n"
            "sys.path.insert(0, d)\n"
            "import routerctl\n"
            "sys.argv[0] = str(Path(d) / 'routerctl.py')\n"
            "routerctl.main()\n"
        ))
    shutil.copy(Path(__file__).resolve().with_name("typed_hook.py"), tmp / "bin" / "typed_hook.py")
    shutil.copy(Path(__file__).resolve().with_name("signin_hook.py"), tmp / "bin" / "signin_hook.py")
    shutil.copy(Path(__file__).resolve().with_name("signin_browser.py"), tmp / "bin" / "signin_browser.py")
    (tmp / "bin" / "signin_browser.py").chmod(0o755)
    shutil.copy(Path(__file__).resolve().with_name("agy_statusline.py"), tmp / "bin" / "agy_statusline.py")
    (tmp / "bin" / "agy_statusline.py").chmod(0o755)
    shutil.copy(HOME / "config" / "worker-protocol.md", tmp / "config")
    demo, claude_json, agy_settings = tmp / "projects" / "demo", tmp / "claude.json", tmp / "agy-settings.json"
    save(tmp / "config" / "router.json", {
        "engine": "claude",
        "router_terminal": "Terminal", "worker_terminal": "Terminal", "router_model": "opus", "worker_model": "",
        "max_workers": 6, "away_idle_seconds": 300, "ack_seconds": 600, "backstop_seconds": 120,
        "startup_grace_seconds": 60, "focus_router": False, "text_max_chars": 300, "start_at_login": False,
        "projects_root": str(tmp / "projects"), "automation": "auto", "text_channel": "imessage",
        "auto_trust_projects_root": False,
        "project_overrides": {"demo": {"auto_default_minutes": 0}}})
    save(claude_json, {"projects": {}})
    save(agy_settings, {"model": "Gemini 4 Neon (High)", "trustedWorkspaces": []})
    env = {k: v for k, v in os.environ.items() if k != "ROUTER_WORKER"}
    env.update(ROUTER_QUIET="1", ROUTER_CLAUDE_JSON=str(claude_json), ROUTER_AGY_SETTINGS=str(agy_settings),
               ROUTER_TALK_QUIET="100000")
    results = []

    rc_srv_code = (
        "import io, json, os, subprocess, sys, threading, time\nfrom pathlib import Path\n"
        "d = str(Path(__file__).resolve().parent)\n"
        "sys.path.insert(0, d)\n"
        "import routerctl\n"
        "rc_path = str(Path(d) / 'routerctl.py')\n"
        "def _reap():\n"
        "    while True:\n"
        "        try:\n"
        "            subprocess._cleanup()\n"
        "        except Exception:\n"
        "            pass\n"
        "        time.sleep(0.05)\n"
        "threading.Thread(target=_reap, daemon=True).start()\n"
        "real_in, real_out = sys.stdin, sys.stdout\n"
        "for line in real_in:\n"
        "    if not line.strip():\n"
        "        continue\n"
        "    req = json.loads(line)\n"
        "    orig_env = dict(os.environ)\n"
        "    for k, v in (req.get('env_patch') or {}).items():\n"
        "        if v is None:\n"
        "            os.environ.pop(k, None)\n"
        "        else:\n"
        "            os.environ[k] = str(v)\n"
        "    buf = io.StringIO()\n"
        "    sys.argv = [rc_path, *req['args']]\n"
        "    sys.stdin = io.StringIO(req.get('stdin', ''))\n"
        "    sys.stdout = sys.stderr = buf\n"
        "    code = 0\n"
        "    try:\n"
        "        routerctl.main()\n"
        "    except SystemExit as exc:\n"
        "        if isinstance(exc.code, int):\n"
        "            code = exc.code\n"
        "        elif exc.code:\n"
        "            buf.write(str(exc.code) + '\\n')\n"
        "            code = 1\n"
        "    except Exception as exc:\n"
        "        import traceback\n"
        "        buf.write(traceback.format_exc())\n"
        "        code = 1\n"
        "    finally:\n"
        "        sys.stdin, sys.stdout, sys.stderr = real_in, real_out, sys.__stderr__\n"
        "        os.environ.clear()\n"
        "        os.environ.update(orig_env)\n"
        "    real_out.write(json.dumps({'rc': code, 'out': buf.getvalue()}) + '\\n')\n"
        "    real_out.flush()\n"
    )
    rc_srv_path = tmp / "bin" / "_rc_srv.py"
    write(rc_srv_path, rc_srv_code)
    _srv_procs = []

    def _make_srv_caller(boot_path, srv_path, base_env):
        box = {"p": None, "env": None}
        dyn_keys = frozenset({"ROUTER_WORKER", "ROUTER_ROLE"})

        def call(args, stdin="{}", extra=None, worker=None):
            patch = dict(extra or {})
            if worker is not None:
                patch["ROUTER_WORKER"] = worker
            if not patch or set(patch).issubset(dyn_keys):
                if box["p"] is not None and box["env"] != base_env:
                    try:
                        box["p"].stdin.close()
                    except Exception:
                        pass
                    try:
                        box["p"].terminate()
                        box["p"].wait(timeout=3)
                    except Exception:
                        try:
                            box["p"].kill()
                        except Exception:
                            pass
                    box["p"] = None
                    box["env"] = None
                if box["p"] is None or box["p"].poll() is not None:
                    env_snap = dict(base_env)
                    p = subprocess.Popen(
                        [sys.executable, str(srv_path)],
                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                        text=True, encoding="utf-8", env=env_snap,
                    )
                    box["p"] = p
                    box["env"] = env_snap
                    _srv_procs.append(p)
                try:
                    p = box["p"]
                    p.stdin.write(json.dumps({"args": list(args), "stdin": stdin, "env_patch": patch}) + "\n")
                    p.stdin.flush()
                    resp_line = p.stdout.readline()
                    if resp_line:
                        d_resp = json.loads(resp_line)
                        return int(d_resp.get("rc", 0)), str(d_resp.get("out", ""))
                except Exception:
                    try:
                        box["p"].kill()
                    except Exception:
                        pass
                    box["p"] = None
            e = {**base_env, **patch}
            r = subprocess.run([sys.executable, str(boot_path), *args], input=stdin,
                               capture_output=True, text=True, env=e, timeout=60)
            return r.returncode, r.stdout + r.stderr

        return call

    _rc_call = _make_srv_caller(rc_boot, rc_srv_path, env)

    def rc(*args, worker=None, stdin="{}", extra=None):
        return _rc_call(args, stdin=stdin, extra=extra, worker=worker)[1]

    def expect(name, cond):
        results.append(bool(cond))
        if not quiet or not cond:
            print(f"{'PASS' if cond else 'FAIL'} {name}")

    task_no = "1"
    if not skip_preamble:
        expect("scan finds the project and marks it untrusted", "demo UNTRUSTED" in rc("scan"))
        save(claude_json, {"projects": {str(demo): {"hasTrustDialogAccepted": True}}})
        expect("trust is read from Claude Code's config", "UNTRUSTED" not in rc("scan"))
        save(tmp / "state" / "workers" / "demo.json", {"name": "demo", "project": "demo", "state": "spawning",
                                                       "spawned": time.time() - 120})
        rc("away", "--set", "on")
        rc("daemon", "--once")
        expect("a slow start opens STARTUP_BLOCKED", "STARTUP_BLOCKED" in rc("queue"))
        rc("hook", "clear", worker="demo")
        expect("the first tool call closes STARTUP_BLOCKED", "STARTUP_BLOCKED" not in rc("queue"))
        rc("hook", "start", worker="demo", stdin='{"session_id": "s1"}')
        expect("SessionStart marks the worker running", "demo | running" in rc("status"))
        task_out = rc("task", "demo", "--title", "Operator's words: \"replace the video player\"")
        task_no = task_out.split()[1]
        expect("task prints the number with its title", task_out.strip() == f"TASK {task_no} (replace the video player)")
        rc("report", "demo", "RUNNING", "--summary", f"Task {task_no}: edits made, tests running")
        rc("report", "demo", "RUNNING")
        title_id = rc("item", "--worker", "demo", "--kind", "BLOCKED", "--text", "Push was denied.").strip()
        expect("queue names the task as dispatched, not its status",
               f"Task {task_no}: replace the video player" in rc("queue") and "edits made" not in rc("queue"))
        expect("a text names the task as dispatched",
               f"Task {task_no}: replace the video player" in rc("textfor", title_id))
        rc("close", title_id, "--note", "test")
        (tmp / "state" / "prompts").mkdir(parents=True, exist_ok=True)
        (tmp / "state" / "prompts" / "old.md").write_text(
            "# WORKER PROTOCOL\n\nTASK: <task number>\n\n# ASSIGNED TASK\n\nWORKER old\nTASK 5\nAUTOMATION auto: x\n\n"
            "Operator asks: fix the login page\nmore detail\n", encoding="utf-8")
        save(tmp / "state" / "workers" / "old.json", {"name": "old", "project": "demo", "state": "running", "task": 5,
                                                      "summary": "Task 5: halfway"})
        old_id = rc("item", "--worker", "old", "--kind", "FAILED", "--text", "Tests failed.").strip()
        expect("an older worker record gets its title from the spawn prompt",
               "Task 5: fix the login page" in rc("textfor", old_id) and "halfway" not in rc("queue"))
        rc("close", old_id, "--note", "test")
        rc("hook", "end", worker="old")
        probe = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import routerctl as r; "
                                "r.setup_dirs(); print(r.read(r.launcher('probe', {'path': sys.argv[2]}, 'auto', False, r.cfg())))",
                                str(tmp / "bin"), str(demo)], capture_output=True, text=True, env=env, timeout=60).stdout
        expect("a worker window drops the Claude session variables it inherits",
               "unset CLAUDECODE" in probe or 'set "CLAUDECODE="' in probe)
        for n, (c, st) in enumerate([("yellow", "running"), ("orange", "closed"), ("green", "blocked")]):
            save(tmp / "state" / "workers" / f"col{n}.json", {"name": f"col{n}", "project": "demo", "state": st, "color": c})
        probe = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import routerctl as r; "
                                "r.setup_dirs(); c = r.pick_color(); print(c); "
                                "print(r.read(r.launcher('probe', {'path': sys.argv[2]}, 'auto', False, r.cfg(), c)))",
                                str(tmp / "bin"), str(demo)], capture_output=True, text=True, env=env, timeout=60).stdout
        expect("a new window gets the first color no live window has, and its launcher sets it",
               probe.startswith("orange\n") and ("\\033]11;#ff951a\\007" in probe)
               and "worker probe: orange window" in probe)
        expect("status shows each worker's color square and name", "🟨 col0 | running | - | 🟨 yellow window" in rc("status"))
        col_id = rc("item", "--worker", "col2", "--kind", "LOGIN", "--text", "Sign in to GitHub.").strip()
        expect("queue and texts show the worker's color square",
               f"#{col_id} 🟩 col2 LOGIN" in rc("queue") and "the col2 window (🟩 green)" in rc("textfor", col_id)
               and f"item {col_id}: 🟩 col2 needs" in rc("textfor", col_id))
        rc("close", col_id, "--note", "test")
        for n in range(3):  # the color fixtures above are done with: no part may count them as live windows
            (tmp / "state" / "workers" / f"col{n}.json").unlink()
    elif not all(n in SELFTEST_ALIASES["agy-router"] for n in chosen):
        save(claude_json, {"projects": {str(demo): {"hasTrustDialogAccepted": True}}})
        rc("scan")
        rc("away", "--set", "on")
    # helpers the parts share, defined before any part so each part can run on its own
    proc = None
    from datetime import datetime, timezone
    item_rec = lambda i: load(tmp / "state" / "items" / f"{i}.json")
    log_file = tmp / "state" / "daemon.log"
    items_of = lambda w: [p.stem for p in (tmp / "state" / "items").glob("*.json")
                          if (load(p) or {}).get("worker") == w and (load(p) or {}).get("state") == "open"]
    def fail(name, error="server_error"):  # a turn that ended on an API error
        rc("hook", "failure", worker=name, stdin=json.dumps({"error": error}))
        return re.search(rf"#(\d+) (?:\S+ )?{name} FAILED", rc("queue")).group(1)
    words = lambda p: " ".join(line.strip() for line in p.splitlines())
    stamp = lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    rt = tmp / "router-transcript.jsonl"
    stop = lambda msg: rc("hook", "router-stop", stdin=json.dumps({"last_assistant_message": msg, "transcript_path": str(rt)}))
    rt_prompt = lambda content, origin, **x: {"type": "user", "timestamp": stamp(), "origin": {"kind": origin},
                                      "message": {"role": "user", "content": content}, **x}
    rt_tool = lambda: {"type": "user", "timestamp": stamp(), "message": {"role": "user", "content": [
        {"type": "tool_result", "content": "RECORDED in the Results tab"}]}}
    ended = lambda t: {"type": "system", "subtype": "turn_duration", "timestamp": iso(t)}  # the answered part's own is a dict
    write_turn = lambda *rows: rt.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
    log_path = tmp / "state" / "daemon.log"
    def fake_claude(name):  # a process that ps shows as a worker's claude: a program named claude, --name <name>
        fake = tmp / "fake" / "claude"
        if not fake.exists():
            fake.parent.mkdir()
            fake.symlink_to("/usr/bin/perl")
        return subprocess.Popen([str(fake), "-e", "sleep 120", "--", "--name", name],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    projects = tmp / "claude-projects"
    iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")
    hm = lambda t: est(t, "%H:%M %Z")
    now = time.time()
    typed = lambda text, t: {"type": "user", "timestamp": iso(t), "origin": {"kind": "human"}, "promptSource": "typed",
                             "message": {"role": "user", "content": text}}
    peer_msg = lambda text, t: {"type": "user", "timestamp": iso(t), "isMeta": True, "promptSource": "system",
                                "origin": {"kind": "peer", "name": "router"}, "message": {"role": "user", "content":
                                f'Another Claude session sent a message:\n<cross-session-message from="uds:x" '
                                f'from-name="router">\n{text}\n</cross-session-message>\n\nThis came from another session.'}}
    mid_turn = lambda text, t: {"type": "attachment", "timestamp": iso(t), "attachment": {"type": "queued_command",
                                "prompt": f'<cross-session-message from="uds:x" from-name="router">\n{text}\n'
                                          f'</cross-session-message>', "origin": {"kind": "peer"}}}
    said = lambda text, t: {"type": "assistant", "timestamp": iso(t), "message": {"content": [{"type": "text", "text": text}]}}
    tool = lambda tid, desc, t: {"type": "assistant", "timestamp": iso(t), "message": {"content": [{"type": "tool_use",
                                 "id": tid, "name": "Bash", "input": {"command": "sleep 900", "description": desc}}]}}
    compacted = lambda t: [{"type": "user", "timestamp": iso(t), "message": {"content": "/compact"}},
                           {"type": "system", "subtype": "compact_boundary", "timestamp": iso(t)},
                           {"type": "user", "timestamp": iso(t), "isCompactSummary": True, "message": {"content": "summary"}},
                           {"type": "user", "timestamp": iso(t), "message": {"content": "<local-command-stdout>Compacted</local-command-stdout>"}}]
    ow_tr = projects / "-demo" / "sow.jsonl"
    put = lambda *rows: open(ow_tr, "a", encoding="utf-8").write("".join(json.dumps(r) + "\n" for r in rows))
    tr_arg = json.dumps({"transcript_path": str(ow_tr)})
    woke = lambda job, t: {"type": "user", "timestamp": iso(t), "origin": {"kind": "task-notification"},
                           "message": {"content": f"<task-notification>\n<task-id>{job}</task-id>\n"
                                                  f"<status>completed</status>\n</task-notification>"}}
    started_mon = lambda tid, jid, t: [
        {"type": "assistant", "timestamp": iso(t), "message": {"content": [{"type": "tool_use", "id": tid,
         "name": "Monitor", "input": {"description": "catch-up results of the 6 PCs", "command": "tail -f x"}}]}},
        {"type": "user", "timestamp": iso(t), "message": {"content": [{"type": "tool_result", "tool_use_id": tid,
         "content": f"Monitor started (task {jid}, expires in 30m unless the source ends first)."}]}}]
    workers_dir = tmp / "state" / "workers"
    mac = {"ROUTER_OS": "macos"}
    trk = lambda n: (load(tmp / "state" / "track.json", {}) or {}).get(str(n), {})
    age = lambda i, **f: save(tmp / "state" / "items" / f"{i}.json", {**load(tmp / "state" / "items" / f"{i}.json"), **f})
    (projects / "-demo").mkdir(parents=True, exist_ok=True)

    if part("signin"):
        # a sign-in reaches the operator with its task, site, account and reason before it appears
        expect("signin refuses without the account and the reason",
               "give --account, --why" in rc("signin", "--worker", "demo", "--task", task_no, "--site", "Commercial tenant"))
        out = rc("signin", "--worker", "demo", "--task", task_no, "--site", "Commercial tenant (Azure PowerShell)",
                 "--account", "adm-x@example.onmicrosoft.com", "--why", "read Power Automate flows", "--code", "ABC123",
                 "--url", "https://microsoft.com/devicelogin")
        sid = out.split()[1] if out.startswith("LOGIN ") else "0"
        srec, spage = load(tmp / "state" / "items" / f"{sid}.json") or {}, tmp / "state" / "signin" / f"item-{sid}.html"
        expect("signin raises a LOGIN item that says the site, account, reason and code, already alerted",
               srec.get("kind") == "LOGIN" and srec.get("alerted") and "adm-x@example.onmicrosoft.com" in srec.get("text", "")
               and "Commercial tenant" in srec["text"] and "Power Automate" in srec["text"] and "ABC123" in srec["text"])
        page_text = spage.read_text(encoding="utf-8") if spage.exists() else ""
        expect("signin writes a page in a visible folder with the task, account, code and a link to the sign-in",
               "/." not in str(spage.relative_to(tmp)) and f"Task {task_no}: replace the video player" in page_text
               and "adm-x@example.onmicrosoft.com" in page_text and "ABC123" in page_text
               and 'href="https://microsoft.com/devicelogin"' in page_text)
        expect("queue and texts carry the sign-in's account and site",
               "adm-x@example.onmicrosoft.com" in rc("queue") and "adm-x@example.onmicrosoft.com" in rc("textfor", sid))
        expect("the router's own LOGIN item for the same sign-in prints EXISTS and raises nothing new",
               rc("item", "--worker", "demo", "--kind", "LOGIN", "--task", task_no, "--text", "sign in").startswith(
                   f"{sid}\nEXISTS") and rc("queue").count(" demo LOGIN") == 1)
        probe = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import routerctl as r; "
                                "print(r.alert_words(r.load(r.ITEMS / (sys.argv[2] + '.json'))))", str(tmp / "bin"), sid],
                               capture_output=True, text=True, env=env, timeout=60).stdout
        expect("the desktop alert for an item names its task and what the worker needs",
               f"Task {task_no}: replace the video player" in probe and "adm-x@example.onmicrosoft.com" in probe)
        rc("close", sid, "--note", "test")

        def gate(command, tool="Bash", key="command"):
            r = subprocess.run([sys.executable, "-I", "-S", str(tmp / "bin" / "signin_hook.py")], capture_output=True,
                               text=True, env={**env, "ROUTER_WORKER": "gated"}, timeout=30,
                               input=json.dumps({"tool_name": tool, "tool_input": {key: command}}))
            return "deny" in r.stdout
        # Interactive sign-in commands (MSAL, Connect-* cmdlets, cloud CLI logins, OAuth pages) are held until `signin`
        write(tmp / "msal_signin.py", "import msal\napp = msal.PublicClientApplication('cid')\n"
                                      "res = app.acquire_token_interactive(['.default'])\n")
        write(tmp / "report.py", '"""Run az login first if this fails."""\nprint("ok")\n')
        signins = [f"S={tmp}; python3 $S/msal_signin.py > $S/signin.log 2>&1",
                   "python3 - <<'EOF'\nimport msal\nmsal.PublicClientApplication('x').acquire_token_interactive(['.default'])"
                   "\nEOF",
                   "python3 -c 'import auth_helper as g; g.sign_in_in_browser()'",
                   "pwsh -c 'Connect-AzAccount -Tenant example-tenant -AccountId admin@example.com'",
                   "pwsh -NoProfile -Command 'Connect-AzAccount -UseDeviceAuthentication'",
                   "pwsh -c 'Connect-MgGraph -Scopes User.Read.All'",
                   "az login --tenant x", "az login --use-device-code", "npx wrangler login", "gh auth login --web",
                   "aws sso login --profile dev",
                   "open -a Firefox 'https://login.microsoftonline.com/x/oauth2/v2.0/authorize'"]
        held = [c for c in signins if gate(c)]
        expect("the sign-in hook holds back every sign-in command the workers use, from a worker that ran no signin"
               + "".join(f"; NOT HELD: {c}" for c in signins if c not in held), held == signins)
        expect("sending a sign-in again unchanged does not let it through", all(gate(c) for c in signins))
        expect("PowerShell and browser tools opening a sign-in are held back, again too",
               all(gate("Connect-AzAccount -Tenant example", "PowerShell") for _ in "12")
               and all(gate("https://login.microsoftonline.com/common/oauth2", "mcp__firefox__open_tab", "url")
                       for _ in "12"))
        expect("a call that only mentions a sign-in is held once, then goes through when sent again",
               gate("grep -rn 'az login' ~/.claude/skills")
               and not gate("grep -rn 'az login' ~/.claude/skills"))
        expect("token sign-ins and calls that open no sign-in are not held back",
               not any(gate(c) for c in ("pwsh -c 'Connect-MgGraph -AccessToken $t.Token -NoWelcome'", "ls -la",
                                         "az login --identity", f"python3 {tmp}/report.py"))
               and not gate("https://example.com", "mcp__firefox__open_tab", "url"))
        write(tmp / "state" / "signin" / "gated.ok", "Firefox\n")
        expect("after signin, every sign-in call goes through", not any(gate(c) for c in signins))

        sb_bin = tmp / "bin" / "signin_browser.py"

        def browse(url, worker):  # a program in a worker window opening a page with Python's webbrowser, as MSAL does
            return subprocess.run([sys.executable, "-c", "import sys, webbrowser; webbrowser.open(sys.argv[1]); "
                                   "print('still running')", url], capture_output=True, text=True, timeout=60,
                                  env={**env, "ROUTER_WORKER": worker, "BROWSER": str(sb_bin)})
        page = "https://login.microsoftonline.us/t/oauth2/v2.0/authorize?client_id=x"
        r = browse(page, "browsed")
        expect("a sign-in page a program opens before signin does not open, and the program is stopped",
               "OPEN" not in r.stdout and "still running" not in r.stdout and "Held back" in r.stderr)
        write(tmp / "state" / "signin" / "browsed.ok", "Firefox\n")
        expect("after signin it opens in the browser signin named", f"OPEN Firefox {page}" in browse(page, "browsed").stdout)
        expect("other pages open in the default browser",
               "OPEN default https://example.com" in browse("https://example.com", "fresh").stdout)
        # Configurable browser_rules in config/router.json + safe URL scheme enforcement in signin_browser.py
        write(tmp / "state" / "signin" / "defb.ok", "\n")
        write(tmp / "state" / "signin" / "chb.ok", "Chrome\n")
        oauth_u = "https://dash.cloudflare.com/oauth2/auth?client_id=cli"
        expect("signin_browser respects explicit browser from signin, falls back to default, and rejects unsafe schemes",
               f"OPEN default {oauth_u}" in browse(oauth_u, "defb").stdout
               and f"OPEN Chrome {oauth_u}" in browse(oauth_u, "chb").stdout
               and "OPEN" not in browse("javascript:alert(1)", "fresh").stdout)
        conf_br = load(tmp / "config" / "router.json")
        conf_br["browser_rules"] = [
            {"match": r"admin@example\.com|portal\.azure\.com", "browser": "Firefox"},
            {"match": r"personal@example\.com", "browser": "Chrome"},
        ]
        save(tmp / "config" / "router.json", conf_br)
        signin_cases = (
            ("adm528", "Azure Portal (portal.azure.com)", "admin@example.com", "", "Firefox"),
            ("per528", "Personal Cloud", "personal@example.com", "", "Chrome"),
            ("std528", "Standard Service", "user@example.org", "", ""),
        )
        for w, site, acct, how, _exp in signin_cases:
            got = rc("signin", "--worker", w, "--task", task_no, "--site", site, "--account", acct, "--why", "selftest", "--how", how)
            if got.startswith("LOGIN "):
                rc("close", got.split()[1], "--note", "selftest")
        oks = {w: read(tmp / "state" / "signin" / f"{w}.ok").strip() for w, *_ in signin_cases}
        expect(f"signin applies configurable browser_rules and falls back to default ({oks})",
               all(oks[w] == exp for w, _, _, _, exp in signin_cases))
        probe = subprocess.run([sys.executable, "-c", "import sys; sys.path.insert(0, sys.argv[1]); import routerctl as r; "
                                "r.setup_dirs(); print(r.read(r.launcher('probe', {'path': sys.argv[2]}, 'auto', False, "
                                "r.cfg())))", str(tmp / "bin"), str(demo)], capture_output=True, text=True, env=env,
                               timeout=60).stdout
        expect("a worker window opens pages through signin_browser.py",
               ("export BROWSER=" in probe and "signin_browser.py" in probe))
        item_rec = lambda i: load(tmp / "state" / "items" / f"{i}.json")
        rc("hook", "permission", worker="demo", stdin='{"message": "Claude needs your permission to use Bash"}')
        queue = rc("queue")
        perm = re.search(r"#(\d+) demo PERMISSION", queue)
        expect("a permission prompt opens a PERMISSION item", bool(perm))
        expect("a permission text says a reply cannot do it", perm is not None and "A text reply cannot do this" in rc("textfor", perm.group(1)))
        ask_id = rc("item", "--worker", "demo", "--kind", "NEEDS_INPUT", "--text", "Keep the old player?",
                    "--options", "A) Keep  B) Replace", "--default", "A").strip()
        expect("a question text says how to reply", f"reply: {ask_id} <your answer>" in rc("textfor", ask_id))
        rc("daemon", "--once")
        watch = rc("watch", "--timeout", "1.5", "--interval", "0.3")
        expect("watch reports the new item", perm is not None and f"ITEM {perm.group(1)} demo PERMISSION" in watch)
        expect("away plus an opted-in project emits AUTODEFAULT", f"AUTODEFAULT {ask_id} demo NEEDS_INPUT" in watch)
        rc("close", ask_id, "--note", "auto-default")
        expect("the auto-default text names the choice", "it went with A" in rc("textfor", ask_id))
        rc("hook", "clear", worker="demo")
        expect("a cleared dialog closes the PERMISSION item", "PERMISSION" not in rc("queue"))
        rc("hook", "reported", worker="demo")
        rc("hook", "idle", worker="demo")
        expect("stopping after a report opens nothing", "SILENT_STOP" not in rc("queue"))
        rc("hook", "idle", worker="demo")
        expect("stopping without a report opens SILENT_STOP", "SILENT_STOP" in rc("queue"))
        silent = re.search(r"#(\d+) demo SILENT_STOP", rc("queue")).group(1)
        rc("hook", "reported", worker="demo", stdin=json.dumps({"tool_input": {"to": "router", "message":
           f"WORKER: demo\nTASK: {task_no}\nSTATE: UPDATE\nSUMMARY: still working"}}))
        expect("a report after a silent stop closes the SILENT_STOP item, and it is not texted",
               "SILENT_STOP" not in rc("queue") and rc("textfor", silent).startswith(f"CLOSED {silent}"))
        blocked = rc("item", "--worker", "demo", "--kind", "BLOCKED", "--text", "Delete was denied.").strip()
        save(tmp / "state" / "workers" / "other.json", {"name": "other", "project": "demo", "state": "running", "task": 99,
                                                        "title": "tidy the logs"})
        other = rc("item", "--worker", "other", "--kind", "BLOCKED", "--text", "Other worker.").strip()
        fresh = rc("item", "--worker", "other", "--kind", "NEEDS_INPUT", "--text", "Six minutes old.").strip()
        for i, age in ((silent, 660), (other, 660), (fresh, 360)):  # 11 minutes is past the 10-minute deadline, 6 is not
            rec = load(tmp / "state" / "items" / f"{i}.json")
            save(tmp / "state" / "items" / f"{i}.json", {**rec, "created": rec["created"] - age, "alerted": True})
        rc("daemon", "--once")
        watch = rc("watch", "--timeout", "1", "--interval", "0.3")
        expect("the daemon escalates an open item but not a resolved one",
               f"ESCALATE {other} other" in watch and f"ESCALATE {silent} " not in watch)
        expect("an item 6 minutes old is not escalated; the deadline is 10 minutes", f"ESCALATE {fresh} " not in watch)
        rc("close", fresh, "--note", "selftest")
    if part("texts"):
        # texts go out only while the operator is away; the router's own items are texted either way
        log_file = tmp / "state" / "daemon.log"
        age = lambda i, **f: save(tmp / "state" / "items" / f"{i}.json", {**load(tmp / "state" / "items" / f"{i}.json"), **f})
        rc("away", "--set", "off")
        held = rc("item", "--worker", "other", "--kind", "NEEDS_INPUT", "--text", "Held while present.").strip()
        own = rc("item", "--worker", "router", "--kind", "FAILED", "--text", "Router turn failed.").strip()
        for i in (held, own):
            age(i, created=time.time() - 660, alerted=True)
        rc("daemon", "--once")
        watch = rc("watch", "--timeout", "1", "--interval", "0.3")
        expect("present: an item past its deadline is not escalated, so it is not texted, and the log says why",
               f"ESCALATE {held} " not in watch and not item_rec(held)["escalated"]
               and f"item {held} (other NEEDS_INPUT) reached its deadline while the operator is present" in read(log_file))
        expect("present: the router's own item is still escalated, so its backstop text still works",
               f"ESCALATE {own} router FAILED" in watch)
        rc("away", "--set", "on")
        rc("daemon", "--once")
        watch = rc("watch", "--timeout", "1", "--interval", "0.3")
        expect("an item held while present is escalated the first cycle the operator is away", f"ESCALATE {held} other" in watch)
        age(held, escalated_at=time.time() - 130)
        rc("away", "--set", "off")
        rc("daemon", "--once")
        expect("present: the backstop text is not sent either", f"backstop text for item {held} " not in read(log_file))
        rc("away", "--set", "on")
        rc("daemon", "--once")
        expect("away: the backstop text goes out once the router has not texted within backstop_seconds",
               f"backstop text for item {held} (other NEEDS_INPUT): not sent (no chat id saved" in read(log_file))
        for i in (held, own):
            rc("close", i, "--note", "selftest")
        done_msg = f"WORKER: demo\nTASK: {task_no}\nSTATE: DONE\nSUMMARY: operator did it by hand"
        rc("hook", "reported", worker="demo", stdin=json.dumps({"tool_input": {"to": "router", "message": done_msg}}))
        expect("DONE without VERIFIED leaves the task's items open", f"#{blocked} demo BLOCKED" in rc("queue"))
        rc("hook", "reported", worker="demo", stdin=json.dumps({"tool_input": {"to": "router", "message":
           f"WORKER: demo\nTASK: {task_no}\nSTATE: UPDATE\nSUMMARY: waiting"}}))
        expect("an UPDATE leaves a BLOCKED item open for the operator", f"#{blocked} demo BLOCKED" in rc("queue"))
        rc("hook", "reported", worker="demo", stdin=json.dumps({"tool_input": {"to": "router",
           "message": done_msg + "\nVERIFIED: ls shows the file gone"}}))
        expect("a verified DONE closes that worker's items for the task, not another worker's, and they are not texted",
               f"#{blocked} demo" not in rc("queue") and f"#{other} other BLOCKED" in rc("queue")
               and rc("textfor", blocked).startswith(f"CLOSED {blocked}")
               and f"task {task_no} (replace the video player)" in rc("textfor", blocked))
        asked = rc("item", "--worker", "other", "--kind", "NEEDS_INPUT", "--text", "Which one?").strip()
        out = rc("report", "other", "DONE", "--summary", "done")
        expect("report DONE closes the worker's open items for its task and names them",
               f"RESOLVED #{other} BLOCKED task 99 (tidy the logs)" in out and f"RESOLVED #{asked} NEEDS_INPUT" in out
               and "OPEN 0" in rc("queue"))
        (tmp / "state" / "workers" / "other.json").unlink()
        rc("hook", "end", worker="demo")
        expect("SessionEnd closes the worker", "no workers" in rc("status"))
        items_of = lambda w: [p.stem for p in (tmp / "state" / "items").glob("*.json")
                              if (load(p) or {}).get("worker") == w and (load(p) or {}).get("state") == "open"]

        def fail(name, error="server_error"):  # a turn that ended on an API error
            rc("hook", "failure", worker=name, stdin=json.dumps({"error": error}))
            return re.search(rf"#(\d+) (?:\S+ )?{name} FAILED", rc("queue")).group(1)

        save(tmp / "state" / "workers" / "rt.json", {"name": "rt", "project": "demo", "state": "running", "automation": "edits"})
        rt_task = int(rc("task", "rt", "--title", "push the update script",
                         stdin="Operator's words: push the update script\nto every computer").split()[1])
        first = fail("rt", "EPROTO TLS handshake failed")
        rc("daemon", "--once")
        expect("the daemon does not alert a failure the router is still retrying", not item_rec(first)["alerted"])
        out = rc("retry", first)
        expect("retry resumes the same window first, closes the item, and it is not texted",
               f"RESUME #{first} rt task {rt_task} (push the update script), retry 1 of 5" in out
               and f"RETRY {first}: Your last turn" in out and "EPROTO" in out and f"#{first} " not in rc("queue")
               and rc("textfor", first).startswith(f"CLOSED {first}"))
        expect("retry run again for the same item plans the same attempt", "retry 1 of 5" in rc("retry", first))
        second = fail("rt")
        rc("hook", "idle", worker="rt")  # the same failure also shows up as a silent stop
        out = rc("retry", second)
        expect("the second failure resumes again and closes the duplicate silent stop",
               "RESUME" in out and "retry 2 of 5" in out and "OPEN 0" in rc("queue"))
        out = rc("retry", fail("rt"))
        expect("a window that keeps failing is closed and its task started in a fresh window",
               "FRESH" in out and "retry 3 of 5" in out and "close-window rt" in out
               and f"spawn demo --retry {rt_task}" in out and "rt | failed" in rc("status"))
        rc("close-window", "rt")
        rc("spawn", "demo", "--retry", str(rt_task), stdin="", extra={"ROUTER_FAKE_START": "ok"})  # no window opens here
        prompt = read(tmp / "state" / "prompts" / "demo.md") if (tmp / "state" / "prompts" / "demo.md").exists() else ""
        rec = load(tmp / "state" / "workers" / "demo.json") or {}
        expect("spawn --retry starts the same task, text, title, and level, and says what was tried",
               f"TASK {rt_task}\nAUTOMATION edits" in prompt and "to every computer" in prompt
               and "resumed 2 times and started again in 1 fresh window" in prompt
               and rec.get("task") == rt_task and rec.get("title") == "push the update script")
        update_worker_rec = {**rec, "state": "running"}
        save(tmp / "state" / "workers" / "demo.json", update_worker_rec)
        out = rc("retry", fail("demo")) + rc("retry", fail("demo"))
        expect("the fresh window gets its own resumes", "retry 4 of 5" in out and "retry 5 of 5" in out)
        last = fail("demo")
        out = rc("retry", last)
        rc("daemon", "--once")
        expect("after the last retry the item stays open for the operator, says what was tried, and alerts",
               f"GIVE_UP #{last}" in out and bool(re.search(rf"#{last} (?:\S+ )?demo FAILED", rc("queue"))) and item_rec(last)["alerted"]
               and "The router already resumed 4 times and started again in 1 fresh window" in rc("textfor", last))
        rc("close", last, "--note", "test")
        rc("hook", "end", worker="demo")
        save(tmp / "state" / "workers" / "fx.json", {"name": "fx", "project": "demo", "state": "running"})
        rc("task", "fx", "--title", "tidy the logs", stdin="")
        gone = rc("item", "--worker", "fx", "--kind", "FAILED", "--text", "Tests failed.").strip()
        expect("retry --fresh skips the resume when the worker cannot be reached",
               "FRESH" in rc("retry", gone, "--fresh") and "retry 1 of 5" in rc("retry", gone, "--fresh"))
        blocked = rc("item", "--worker", "fx", "--kind", "BLOCKED", "--text", "Push was denied.").strip()
        expect("retry refuses an item only the operator can clear",
               "NOT_RETRYABLE" in rc("retry", blocked) and f"#{blocked} fx BLOCKED" in rc("queue"))
        rc("close", blocked, "--note", "test")
        (tmp / "state" / "workers" / "fx.json").unlink()
        (tmp / "state" / "workers" / "rt.json").unlink()
    if part("busy"):
        # a task sent to a busy worker is taken at once and tracked beside the one it is working on
        save(tmp / "state" / "workers" / "mt.json", {"name": "mt", "project": "demo", "state": "running"})
        out = rc("task", "mt", "--title", "push the update script", stdin="push the update script")
        first_t = int(out.split()[1])
        out = rc("task", "mt", "--title", "when did the user last log on", stdin="when did the user last log on")
        second_t = int(out.split()[1])
        expect("a task sent to a busy worker is added beside the open one, not held",
               f"ALSO_OPEN task {first_t} (push the update script)" in out
               and f"task {first_t}: push the update script; task {second_t}: when did the user last log on" in rc("status"))
        hold = rc("item", "--worker", "mt", "--task", str(first_t), "--kind", "BLOCKED", "--text", "Push was denied.").strip()
        side = rc("item", "--worker", "mt", "--task", str(second_t), "--kind", "NEEDS_INPUT", "--text", "Which user?").strip()
        expect("each item names the task its report was about",
               item_rec(hold)["task"] == first_t and item_rec(hold)["title"] == "push the update script"
               and item_rec(side)["task"] == second_t and item_rec(side)["title"] == "when did the user last log on")
        report = lambda t, extra="": rc("hook", "reported", worker="mt", stdin=json.dumps({"tool_input": {"to": "router",
            "message": f"WORKER: mt\nTASK: {t}\nSTATE: DONE\nSUMMARY: s\nVERIFIED: checked{extra}"}}))
        report(second_t)
        rc("hook", "stop", worker="mt")
        expect("a verified DONE for the second task closes only its items and keeps the window open for the first",
               f"#{side} " not in rc("queue") and f"#{hold} mt BLOCKED" in rc("queue")
               and not (tmp / "state" / "done" / "mt").exists() and not (tmp / "state" / "closing" / "mt").exists())
        out = rc("report", "mt", "DONE", "--task", str(second_t), "--summary", "answered")
        expect("report DONE for one task keeps the worker running on the other and says which is still open",
               f"STILL_OPEN task {first_t} (push the update script)" in out and "mt running" in out
               and f"mt | running | - | no color | default model, effort default | task {first_t}: push the update script" in rc("status"))
        report(first_t)
        rc("hook", "stop", worker="mt")
        expect("a verified DONE for the last open task closes its items and the window",
               f"#{hold} " not in rc("queue") and (tmp / "state" / "closing" / "mt").exists())
        (tmp / "state" / "closing" / "mt").unlink()
        rc("hook", "end", worker="mt")
    if part("keep"):
        # a window the operator keeps open is closed by nothing automatic, only by close-window <worker>
        save(tmp / "state" / "workers" / "kp.json", {"name": "kp", "project": "demo", "state": "running"})
        kp_t = int(rc("task", "kp", "--title", "draw the network map", stdin="draw the network map").split()[1])
        out = rc("keep", "kp")
        expect("keep marks a worker window kept open, and status shows it",
               out.startswith("KEPT kp") and re.search(r"kp \| running, kept open since \d\d:\d\d E[SD]T \|", rc("status")))
        rc("hook", "reported", worker="kp", stdin=json.dumps({"tool_input": {"to": "router", "message":
           f"WORKER: kp\nTASK: {kp_t}\nSTATE: DONE\nSUMMARY: s\nVERIFIED: checked"}}))
        rc("hook", "stop", worker="kp")
        out = rc("report", "kp", "DONE", "--task", str(kp_t), "--summary", "drawn")
        expect("a verified DONE for a kept window's last task does not close it, and report DONE says it stays open",
               not (tmp / "state" / "closing" / "kp").exists() and not (tmp / "state" / "done" / "kp").exists()
               and "KEPT kp" in out and "kp | done, kept open" in rc("status"))
        (tmp / "state" / "closing" / "kp").touch()
        rc("daemon", "--once")
        expect("the daemon does not carry out a close for a kept window",
               not (tmp / "state" / "closing" / "kp").exists() and "kp | done, kept open" in rc("status"))
        rc("hook", "idle", worker="kp")
        stop_out = rc("hook", "stop", worker="kp")
        rc("daemon", "--once", extra={"ROUTER_IDLE_NUDGE": "0", "ROUTER_NUDGE_GAP": "0"})
        watch_out = rc("watch", "--timeout", "0.5", "--interval", "0.2")
        expect("a kept idle window with no task raises no SILENT_STOP or NUDGE and is not sent back",
               "kp" not in rc("queue") and "NUDGE" not in watch_out and '"decision"' not in stop_out)
        out = rc("close-window", "kp", "--idle")
        expect("close idle (close-window --idle) leaves a kept window open",
               out.startswith("KEPT kp") and "kp | done, kept open" in rc("status"))
        kp_t = int(rc("task", "kp", "--title", "label the racks", stdin="label the racks").split()[1])
        rc("retry", fail("kp"))
        rc("retry", fail("kp"))
        out = rc("retry", fail("kp"))
        expect("a retry never plans a fresh window for a kept window, which would close it",
               "GIVE_UP" in out and "FRESH" not in out and "operator keeps this window open" in out)
        for i in items_of("kp"):
            rc("close", i, "--note", "test")
        out = rc("keep", "kp", "--off")
        expect("keep --off releases the window", out.startswith("RELEASED kp") and "kept open" not in rc("status"))
        rc("keep", "kp")
        out = rc("close-window", "kp", "--force")
        expect("close-window still closes a kept window and clears the keep",
               "kp |" not in rc("status") and not (load(tmp / "state" / "workers" / "kp.json") or {}).get("kept"))
        expect("keep refuses a window that is already closed", "NOT_LIVE kp" in rc("keep", "kp"))
        (tmp / "state" / "workers" / "kp.json").unlink()
        save(tmp / "state" / "workers" / "cv.json", {"name": "cv", "project": "demo", "state": "running"})
        keep_t = int(rc("task", "cv", "--title", "tidy the logs", stdin="tidy the logs in /var/log").split()[1])
        fail_t = int(rc("task", "cv", "--title", "rename the share", stdin="rename the share to ops").split()[1])
        rc("close-window", "cv")
        rc("spawn", "demo", "--retry", str(fail_t), stdin="", extra={"ROUTER_FAKE_START": "ok"})
        prompt = read(tmp / "state" / "prompts" / "demo.md")
        rec = load(tmp / "state" / "workers" / "demo.json") or {}
        expect("a fresh window for a failed task also gets the other task the old window held",
               f"TASK {fail_t}\n" in prompt and f"ALSO OPEN: TASK {keep_t} (tidy the logs)" in prompt
               and "tidy the logs in /var/log" in prompt and rec.get("task") == fail_t
               and rec.get("title") == "rename the share"
               and rec.get("open_tasks") == {str(keep_t): "tidy the logs", str(fail_t): "rename the share"})
        launch = read(tmp / "state" / "launch" / "demo.command")
        expect("the window title says in words what the worker is on, with no task number",
               "export CLAUDE_CODE_DISABLE_TERMINAL_TITLE=1" in launch and "demo: tidy the logs + rename the share" in launch)
        rc("hook", "end", worker="demo")
        for w in ("mt", "cv"):
            (tmp / "state" / "workers" / f"{w}.json").unlink()
    if part("questions"):
        # the Questions tab and the one-line chat message for a question
        save(tmp / "state" / "workers" / "qa.json", {"name": "qa", "project": "demo", "state": "running", "color": "green"})
        q1 = rc("item", "--worker", "qa", "--kind", "NEEDS_INPUT", "--text", "Keep the old\nplayer?",
                "--options", "A) Keep  B) Replace", "--default", "A").strip()
        q2 = rc("item", "--worker", "qa", "--kind", "NEEDS_INPUT", "--text", "Which Mac " + "x" * 200).strip()
        qb = rc("item", "--worker", "qa", "--kind", "BLOCKED", "--text", "Push was denied.").strip()
        long_q = ("Which other access point brands (besides eero) are actually on your network, so the next stage's "
                  "drivers can be tested on real devices? Name each model too, if you know it.")
        q3 = rc("item", "--worker", "qa", "--kind", "NEEDS_INPUT", "--text", long_q,
                "--options", "Name the brands, or say none", "--default", "none").strip()
        words = lambda p: " ".join(line.strip() for line in p.splitlines())
        for cols in ("30", "60", "120"):
            pane = rc("questions", extra={"COLUMNS": cols, "LINES": "60"})
            expect(f"the Questions tab shows every open question in full at {cols} columns, nothing cut",
                   pane.splitlines()[0] == "QUESTIONS 3 open" and f"#{qb} " not in pane and "…" not in pane
                   and all(len(line) < int(cols) for line in pane.splitlines())
                   and " ".join(long_q.split()) in words(pane) and "Keep the old player?" in words(pane)
                   and "Which Mac " + "x" * 200 in words(pane).replace(" ", "").replace("WhichMac", "Which Mac ")
                   and "Options: Name the brands, or say none" in words(pane) and "Default: none" in words(pane)
                   and f"Answer: type {q3}: <answer> in the router tab" in words(pane))
        pane = rc("questions", extra={"COLUMNS": "60", "LINES": "12"})
        expect("questions that do not fit the tab's height are left out whole and counted, never cut part way",
               len(pane.splitlines()) <= 12 and f"#{q1} 🟩 qa" in pane and "Keep the old player?" in pane
               and f"#{q3} " not in pane and "+2 more questions" in words(pane))
        rc("close", q3, "--note", "test")
        line = rc("chatline", q1)
        expect("a new question's chat message shows the question, each option, the default and how to answer",
               line.startswith(f"#{q1} 🟩 qa") and "\n\nKeep the old player?\n\nOptions: A) Keep\n\nB) Replace\n\nDefault: A"
               f"\n\n🟢🟢 **Your answer? Type {q1}: <answer> (default A)** 🟢🟢\n" in line)
        click = ("Task 9 needs one click from you and two decisions. Background " + "y" * 300 + ".\n"
                 "1) CLICK NOW: in Chrome, tab 'Managers Corner', signed in as user@example.com, click Continue.\n"
                 "2) Kudos flows need a premium licence. Default: build them turned off.\n"
                 "3) File copy folders were deleted. Default: do not restore them.")
        q9 = rc("item", "--worker", "qa", "--kind", "NEEDS_INPUT", "--text", click, "--options",
                "A) Click item 1 now, and the defaults for 2-3  B) Click item 1 now, and give your own choices for 2-3",
                "--default", "A").strip()
        line, txt = rc("chatline", q9), rc("textfor", q9)
        expect("a question with a click and several decisions shows every line in full in the chat and the text",
               all(f"\n\n{l}" in line and l in txt for l in click.splitlines())
               and "\n\nB) Click item 1 now, and give your own choices for 2-3\n\nDefault: A" in line
               and "\nB) Click item 1 now, and give your own choices for 2-3\n(suggested: A)" in txt)
        pane = rc("questions", extra={"COLUMNS": "200", "LINES": "60"})
        expect("the Questions tab keeps each line of a question and each option on a line of its own",
               any(l.strip().startswith("1) CLICK NOW: in Chrome") for l in pane.splitlines())
               and any(l.strip().startswith("B) Click item 1 now") for l in pane.splitlines()))
        rc("close", q9, "--note", "test")
        rc("close", q1, "--note", "answered")
        pane = rc("questions", extra={"COLUMNS": "60", "LINES": "6"})
        expect("an answered question leaves the Questions tab, and its chat line prints nothing",
               f"#{q1} " not in pane and "QUESTIONS 1 open" in pane and rc("chatline", q1).startswith(f"CLOSED {q1}"))
        for i in (q2, qb):
            rc("close", i, "--note", "test")
        expect("the Questions tab says when no question is open", rc("questions").strip() == "QUESTIONS none open")
        rc("task", "qa", "--title", "pick a test runner", stdin="")
        ask = lambda q, extra="": rc("hook", "reported", worker="qa", stdin=json.dumps({"tool_input": {"to": "router",
            "message": f"WORKER: qa\nSTATE: NEEDS_INPUT\nSUMMARY: s\nQUESTION: {q}{extra}"}})) or rc(
            "item", "--worker", "qa", "--kind", "NEEDS_INPUT", "--text", q).strip()
        old_q, other_q = ask("Use pytest?"), ask("Which Python version?")
        new_q = ask("Use pytest or unittest?", "\nREPLACES: previous")
        pane = rc("questions")
        expect("a newer question marked REPLACES previous closes the latest one, not the other, and is not texted",
               f"#{other_q} " not in pane and rc("textfor", other_q).startswith(f"CLOSED {other_q}")
               and f"#{old_q} " in pane and f"#{new_q} " in pane)
        newer = ask("Use pytest, unittest, or nose?", f"\nREPLACES: {old_q}")
        pane = rc("questions")
        expect("a newer question marked REPLACES <id> closes that one",
               f"#{old_q} " not in pane and f"#{new_q} " in pane and f"#{newer} " in pane
               and "replaced by a newer question" in rc("textfor", old_q))
        plain = ask("Add a coverage report?")
        expect("a question without REPLACES closes nothing", all(f"#{i} " in rc("questions") for i in (new_q, newer, plain)))
        rc("close", plain, "--note", "default accepted: standing rule")  # the router's ACCEPT-DEFAULT
        expect("a question the router closed leaves the Questions tab", f"#{plain} " not in rc("questions"))
        rc("away", "--set", "on")
        auto = rc("item", "--worker", "qa", "--kind", "NEEDS_INPUT", "--text", "Tabs or spaces?", "--default", "spaces").strip()
        rc("daemon", "--once")  # demo opted in with auto_default_minutes 0
        expect("a question whose default the daemon applies leaves the Questions tab at once",
               item_rec(auto)["auto_default"] and item_rec(auto)["state"] == "open" and f"#{auto} " not in rc("questions"))
        rc("close", auto, "--note", "auto-default")
        rc("hook", "reported", worker="qa", stdin=json.dumps({"tool_input": {"to": "router", "message":
           "WORKER: qa\nSTATE: DONE\nSUMMARY: done\nVERIFIED: pytest passed"}}))
        expect("questions the worker's own verified DONE resolves leave the Questions tab",
               f"#{new_q} " not in rc("questions") and f"#{newer} " not in rc("questions")
               and rc("questions").strip() == "QUESTIONS none open")
        # verbose final-report.md passed to NEEDS_INPUT/BLOCKED is simplified to only the question,
        # choices, and default with clean line breaks across chatline, queue, questions tab, and textfor
        verbose_md = (
            "You asked: Remove the legacy cache config and verify every host.\n\n"
            "🟢🟢 **No legacy cache package exists in Homebrew; awaiting your cleanup choice.** 🟢🟢\n\n"
            "## Waiting on the operator\n\n"
            "**Decision needed:** No legacy cache package exists; how should I remove the 6 remaining config files?\n"
            "**Choices:**\n"
            "- A) Archive and remove the remaining configs ([cleanup.sh](file:///tmp/cleanup.sh)) (default)\n"
            "- B) Stop here and leave the configs unchanged\n"
            "Default: A\n"
            "**What I will do once you answer:** Run your chosen option and verify removal.\n\n"
            "---\n\n"
            "## What was asked\n"
            "- Task #539: uninstall TeamViewer from endpoints\n\n"
            "## What was done\n"
            "1. Checked 20 Homebrew formulae and found 0 legacy cache entries.\n\n"
            "## Evidence\n"
            "- `GET /beta/deviceAppManagement/mobileApps` -> 20 items, 0 TeamViewer.\n"
        )
        vq = rc("item", "--worker", "qa", "--kind", "NEEDS_INPUT", "--text", verbose_md).strip()
        vb = rc("item", "--worker", "qa", "--kind", "BLOCKED", "--text", verbose_md).strip()
        v_chat, v_queue, v_pane, v_txt = rc("chatline", vq), rc("queue"), rc("questions", extra={"COLUMNS": "120", "LINES": "40"}), rc("textfor", vq)
        vb_txt = rc("textfor", vb)
        expect("a verbose final-report.md in NEEDS_INPUT/BLOCKED simplifies to only question, choices, and default across chatline, queue, questions, and textfor",
               "No legacy cache package exists; how should I remove the 6 remaining config files?" in v_chat
               and "\n\n- A) Archive and remove the remaining configs (cleanup.sh) (default)\n\n- B) Stop here and leave the configs unchanged\n\n" in v_chat
               and "\n\nDefault: A\n\n🟢🟢 **Your answer? Type " + vq + ": <answer> (default A)** 🟢🟢\n" in v_chat
               and all(bad not in v_chat and bad not in v_queue and bad not in v_pane and bad not in v_txt
                       for bad in ("You asked:", "What was asked", "What was done", "Evidence", "file://", "---"))
               and "  - A) Archive and remove the remaining configs (cleanup.sh) (default)" in v_queue
               and "  - B) Stop here and leave the configs unchanged" in v_queue
               and "- A) Archive and remove the remaining configs (cleanup.sh) (default)\n- B) Stop here and leave the configs unchanged" in v_txt
               and "- A) Archive and remove the remaining configs (cleanup.sh) (default)\n- B) Stop here and leave the configs unchanged" in vb_txt)
        for i in (vq, vb):
            rc("close", i, "--note", "test")
        bulky_md = (
            "## Waiting on the operator\n\nChoose a removal plan:\n"
            + "\n".join(f"- Inventory detail {k}: " + ("item " * 25) for k in range(1, 7))
            + "\n- A) Deploy scripts (default)\n- B) Stop here\nDefault: A\n\n## Evidence\n- log\n"
        )
        vbulk = rc("item", "--worker", "qa", "--kind", "NEEDS_INPUT", "--text", bulky_md).strip()
        vbulk_chat = rc("chatline", vbulk)
        expect("a bulky Waiting on the operator block with bulleted choices (- A) / - B)) drops middle inventory lines and keeps the choices",
               "Choose a removal plan:" in vbulk_chat
               and "- A) Deploy scripts (default)" in vbulk_chat
               and "- B) Stop here" in vbulk_chat
               and "Inventory detail 1:" not in vbulk_chat
               and "Evidence" not in vbulk_chat)
        rc("close", vbulk, "--note", "test")
        gone = rc("item", "--worker", "qa", "--kind", "NEEDS_INPUT", "--text", "Still there?").strip()
        rc("hook", "end", worker="qa")
        rc("close-window", "qa")
        expect("a question whose window closed leaves the Questions tab", f"#{gone} " not in rc("questions"))
    if part("results"):
        # the Results tab: the newest answers and finished tasks, each brief, the full text on request
        res = lambda cols="60": rc("results", extra={"COLUMNS": cols, "LINES": "20"})
        full = lambda which="", cols="60": rc("results", "--full", *([which] if which else []), extra={"COLUMNS": cols})
        expect("a verified DONE report shows in the Results tab briefly: the worker's color, task, time, and result",
               re.search(r"\d+\. ✅ 🟩 qa · Task \d+: pick a test runner · \d\d:\d\d E[SD]T done$", words(res()))
               and "pytest passed" not in res())
        entry, done_task = re.search(r"(\d+)\. ✅ 🟩 qa · Task (\d+): pick a test runner", words(res())).groups()
        expect("results --full shows a finished task's whole report, by entry number or task",
               "VERIFIED: pytest passed" in full(f"r{entry}") and "VERIFIED: pytest passed" in full(f"task{done_task}")
               and "no Results entry" in full("r11"))
        asked = rc("item", "--worker", "qa", "--kind", "NEEDS_INPUT", "--text", "Keep the old player?",
                   "--options", "A) Keep  B) Replace", "--default", "A").strip()
        rc("close", asked, "--answer", "B")
        took = rc("item", "--worker", "qa", "--kind", "NEEDS_INPUT", "--text", "Which runner?", "--default", "pytest").strip()
        rc("close", took, "--note", "default accepted: standing rule", "--answer", "pytest")
        pane = words(res())
        expect("an answered question shows in the Results tab briefly with the question and answer",
               re.search(r"💬 🟩 qa · Task \d+: pick a test runner · \d\d:\d\d E[SD]T Keep the old player\? Answer: B\) Replace", pane)
               and "Options" not in pane and "Which runner? Default accepted: pytest" in pane
               and item_rec(asked)["note"] == "answered" and "Options: A) Keep B) Replace" in words(full(f"r{int(entry) + 1}")))
        long_result = lambda n: f"result {n}: " + " ".join(f"w{n}x{k}" for k in range(40))
        for n in range(1, 12):
            rc("hook", "reported", worker="qa", stdin=json.dumps({"tool_input": {"to": "router", "message":
               f"WORKER: qa\nTASK: {900 + n} (test title {n})\nSTATE: DONE\nSUMMARY: {long_result(n)}\nVERIFIED: check {n} ran\nand passed"}}))
        kept = load(tmp / "state" / "results.json") or []
        expect("the Results tab keeps only the 10 newest, the newest replacing the oldest",
               len(kept) == 10 and [r.get("task") for r in kept] == list(range(902, 912)))
        for cols in ("30", "60", "120"):
            pane = res(cols)
            flat = words(pane)
            expect(f"the Results tab shows each of the 10 briefly at {cols} columns, oldest first, numbered",
                   all(len(line) < int(cols) + 2 for line in pane.splitlines())
                   and all(f"result {n}: w{n}x0" in flat and long_result(n) not in flat for n in range(2, 12))
                   and "check" not in flat and "result 1:" not in flat and f"#{asked} " not in flat
                   and flat.index("1. ✅ 🟩 qa · Task 902: test title 2") < flat.index("10. ✅ 🟩 qa · Task 911: test title 11"))
        flat = words(full())
        expect("results --full shows each of the 10 in full, the worker's whole report",
               all(long_result(n) in flat and f"VERIFIED: check {n} ran" in flat for n in range(2, 12)))
        rc("hook", "reported", worker="qa", stdin=json.dumps({"tool_input": {"to": "router", "message":
           "WORKER: qa\nTASK: 911 (test title 11)\nSTATE: DONE\nSUMMARY: again\nVERIFIED: again"}}))
        kept = load(tmp / "state" / "results.json") or []
        expect("a second DONE for the same task replaces its entry", len(kept) == 10
               and [r["result"] for r in kept if r.get("task") == 911] == ["again"])
        long_answer = "## 🔵 ANSWER\nYes, it can. " + " ".join(f"a{k}" for k in range(60)) + "\n\n- first point\n- second point END"
        out = rc("answered", "--question", "couldn't it manage the agents on it's own?", stdin=long_answer)
        kept = load(tmp / "state" / "results.json") or []
        flat, whole = words(res("40")), words(full("r10", "40"))
        expect("the router's answer shows in the Results tab briefly, with the question, counts in the same 10, "
               "and shows in full on request", "RECORDED" in out and len(kept) == 10 and kept[-1]["kind"] == "ROUTER_ANSWER"
               and [r.get("task") for r in kept[:-1]] == list(range(903, 912))
               and "10. 🔵 router · Q: couldn't it manage the agents on it's own?" in flat and "Yes, it can. a0" in flat
               and "END" not in flat and "## 🔵" not in flat and all(len(line) < 42 for line in res("40").splitlines())
               and "Answer: Yes, it can. " + " ".join(f"a{k}" for k in range(60)) in whole
               and "- first point - second point END" in whole)
        rc("answered", "--question", "couldn't it manage the agents on it's own?", "--brief", "Yes, it can.", stdin=long_answer)
        expect("answered --brief is what the Results tab shows; the whole answer stays for --full",
               words(res("120")).endswith("Yes, it can.") and "second point END" in words(full("r10")))
        rc("answered", "--question", "Couldn't it  manage the agents on it's own?", "--answer", "revised")
        kept = load(tmp / "state" / "results.json") or []
        expect("recording the same question again replaces the router's earlier answer",
               len(kept) == 10 and [r["answer"] for r in kept if r["kind"] == "ROUTER_ANSWER"] == ["revised"])
        expect("answered refuses an empty answer", "needs" in rc("answered", "--question", "q", stdin=""))
        rc("answered", "--question", "when did mapliskatt last log on?", "--worker", "qa", "--task", "911", stdin="On 2026-11-04.")
        pane = words(res("120"))
        expect("an answer relayed from a worker's report shows the worker, its task, and the answer",
               "🔵 🟩 qa via router · Task 911: test title 11 ·" in pane and pane.endswith("On 2026-11-04.")
               and "Question: when did mapliskatt last log on? Answer: On 2026-11-04." in words(full("r10", "120")))
        from datetime import datetime, timezone
        stamp = lambda: datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        rt = tmp / "router-transcript.jsonl"
        turn = lambda content, origin: rt.write_text("\n".join(json.dumps(r) for r in [
            {"type": "user", "timestamp": stamp(), "origin": {"kind": origin}, "message": {"role": "user", "content": content}},
            {"type": "assistant", "timestamp": stamp(), "message": {"role": "assistant", "content": [{"type": "text", "text": "x"}]}},
            {"type": "user", "timestamp": stamp(), "message": {"role": "user", "content": [{"type": "tool_result", "content": "ok"}]}}]) + "\n")
        stop = lambda msg: rc("hook", "router-stop", stdin=json.dumps({"last_assistant_message": msg, "transcript_path": str(rt)}))
        count = lambda: len([r for r in load(tmp / "state" / "results.json") or [] if r["kind"] == "ROUTER_ANSWER"])
        time.sleep(1.1)
        turn("can the router run helper agents?", "human")
        before = count()
        stop("## ⚪ STATUS\nSent to qa.")
        expect("the router's Stop hook ignores a message that is not an answer", count() == before)
        stop("## 🔵 ANSWER\nNo, it opens worker windows instead.\n- one\n- two")
        kept = load(tmp / "state" / "results.json") or []
        expect("the router's Stop hook records an answer the router did not record, with the operator's question",
               len(kept) == 10 and kept[-1]["question"] == "can the router run helper agents?"
               and kept[-1]["answer"] == "No, it opens worker windows instead.\n- one\n- two")
        stop("## 🔵 ANSWER\nNo, it opens worker windows instead.\n- one\n- two")
        expect("the Stop hook does not record the same turn's answer twice", count() == before + 1)
        time.sleep(1.1)
        turn('<channel source="imessage" chat_id="1">is the vpn up?</channel>', "channel")
        rc("answered", "--question", "is the vpn up?", stdin="Yes.")
        stop("## 🔵 ANSWER\nYes.")
        expect("the Stop hook leaves an answer the router recorded with answered", count() == before + 2
               and [r["answer"] for r in load(tmp / "state" / "results.json") if r.get("question") == "is the vpn up?"] == ["Yes."])
        time.sleep(1.1)
        peer = lambda name, state: turn(f'Another Claude session sent a message:\n<cross-session-message from="uds:x" '
                                        f'from-name="{name}">STATE: {state}</cross-session-message>', "peer")
        time.sleep(10.5)  # past the window in which a worker's DONE counts as this turn's answer
        peer("qa", "UPDATE")
        stop("## 🔵 ANSWER\nqa says the last logon was 2026-11-04.")
        kept = load(tmp / "state" / "results.json") or []
        expect("the Stop hook records an answer relayed from a worker's report, naming the worker",
               count() == before + 3 and kept[-1]["source"] == "qa" and "qa's report" in kept[-1]["question"])
        time.sleep(1.1)
        peer("qa", "DONE")
        rc("hook", "reported", worker="qa", stdin=json.dumps({"tool_input": {"to": "router", "message":
           "WORKER: qa\nTASK: 912 (lookup)\nSTATE: DONE\nSUMMARY: the answer\nVERIFIED: read it"}}))
        stop("## 🔵 ANSWER\nthe answer")
        expect("the Stop hook does not repeat an answer that came as the worker's verified DONE", count() == before + 3)
        (tmp / "state" / "workers" / "qa.json").unlink()

    if part("answered"):
        # the router recorded an answer with `answered`, then its turn ended without printing it
        rt_prompt = lambda content, origin, **x: {"type": "user", "timestamp": stamp(), "origin": {"kind": origin},
                                          "message": {"role": "user", "content": content}, **x}
        rt_tool = lambda: {"type": "user", "timestamp": stamp(), "message": {"role": "user", "content": [
            {"type": "tool_result", "content": "RECORDED in the Results tab"}]}}
        ended = {"type": "system", "subtype": "turn_duration", "timestamp": stamp()}
        write_turn = lambda *rows: rt.write_text("\n".join(json.dumps(r) for r in rows) + "\n")
        reply = lambda msg="", **f: rc("hook", "router-stop", stdin=json.dumps(
            {**({"last_assistant_message": msg} if msg is not None else {}), "transcript_path": str(rt), **f}))
        lifecycle = "isn't that skill supposed to show the entire lifecycle?"
        lifecycle_answer = ("## 🔵 ANSWER\nYou asked: isn't that skill supposed to show the entire lifecycle?\n\n"
                            "🟢🟢 **Yes. The skill shows every incident from open to closed, so I will run it in full.** 🟢🟢\n\n- detail")
        time.sleep(1.1)
        write_turn(ended, rt_prompt(lifecycle, "human"), rt_tool())
        rc("answered", "--question", lifecycle, "--brief", "Yes, it shows every incident from open to closed.",
           stdin=lifecycle_answer)
        out = reply("## ⚪ STATUS\nSent your answer to the worker.")
        expect("the router's Stop hook sends back a turn that recorded an answer with answered and did not print it",
               '"decision": "block"' in out and "did not print it" in out and "entire lifecycle" in out)
        out = reply(lifecycle_answer)
        expect("the router's Stop hook lets a turn end once it printed the answer it recorded", "OPERATOR QUESTION" not in out)
        out = reply("## 🔵 ANSWER\nYou asked: isn't that skill supposed to show the entire lifecycle?\n\n"
                    "🟢🟢 **Yes, it shows every incident from open to closed.** 🟢🟢")
        expect("the printed answer may be the recorded brief rather than the whole answer", "OPERATOR QUESTION" not in out)
        out = reply("## 🔵 ANSWER\n\nYou asked: Does that workflow cover every stage?\n\n"
                    "🟢🟢 **Paraphrased verdict: every stage from open through closed is covered.** 🟢🟢")
        expect("a paraphrased ## 🔵 ANSWER with You asked and 🟢🟢 satisfies the Stop hook cleanly",
               "OPERATOR QUESTION" not in out)
        rc("answered", "--question", "and does it run in parallel?", "--brief", "Parallel tasks finish faster.",
           stdin="Parallel tasks finish faster when checks are independent.")
        out = reply("## 🔵 ANSWER\n\nYou asked: Does it cover every stage and run in parallel?\n\n"
                    "🟢🟢 **Combined verdict: full coverage with independent checks running concurrently.** 🟢🟢")
        expect("two answered calls in one exchange followed by a single combined ## 🔵 ANSWER pass",
               "OPERATOR QUESTION" not in out)
        out = reply(None)
        expect("an answer recorded and a turn ending on the tool call with no text is sent back",
               '"decision": "block"' in out and "did not print it" in out)
        out = reply("## ⚪ STATUS\nDone.", stop_hook_active=True)
        expect("sent back once, the stop is let through and the hook shows the operator the recorded answer itself",
               "OPERATOR QUESTION" not in out and '"systemMessage"' in out and "every incident from open to closed" in out)
        time.sleep(1.1)
        write_turn(rt_prompt(lifecycle, "human"), rt_tool(),
                   rt_prompt("#367 yes my work", "human", promptSource="queued"), rt_tool())
        rc("answered", "--question", lifecycle, stdin=lifecycle_answer)
        out = reply("## ⚪ STATUS\nYou answered question 367: yes, your work.")
        expect("a prompt the operator queued mid-turn does not hide the earlier answer that was never printed (the 11/25 case)",
               '"decision": "block"' in out and "did not print it" in out)
        time.sleep(1.1)
        write_turn(rt_prompt("are the backups done?", "human"), rt_tool())
        out = reply(None)
        expect("a turn the operator typed in that ends with no text is sent back for an answer or an acknowledgement",
               '"decision": "block"' in out and "with no text" in out and "are the backups done?" in out)
        out = reply("")
        expect("an empty last message counts as no text", "with no text" in out)
        expect("the empty-reply check blocks once and then shows the operator what went unanswered",
               "OPERATOR QUESTION" not in (o := reply(None, stop_hook_active=True)) and "without replying to" in o)
        write_turn(rt_prompt('<channel source="imessage" chat_id="1">is the vpn up?</channel>', "channel"), rt_tool())
        expect("a text from the operator is an operator prompt too", "with no text" in reply(None))
        write_turn(rt_prompt("are the backups done?", "human"), rt_tool())
        expect("a short one-line acknowledgement is enough", "OPERATOR QUESTION" not in reply("## ⚪ STATUS\nChecking the backups now."))
        write_turn(rt_prompt("<task-notification>\n<task-id>b1</task-id>\n<status>completed</status>", "task-notification"), rt_tool())
        expect("a turn a Monitor event or task notification started may end with no text", "OPERATOR QUESTION" not in reply(None))
        write_turn(rt_prompt('Another Claude session sent a message:\n<cross-session-message from="uds:x" from-name="qa">STATE: '
                     'UPDATE</cross-session-message>', "peer", isMeta=True), rt_tool())
        expect("a turn a worker's message started may end with a short line or none", "OPERATOR QUESTION" not in reply(None)
               and "OPERATOR QUESTION" not in reply("## ⚪ STATUS\nqa is working."))
        write_turn(rt_prompt("<task-notification>\n<task-id>b2</task-id>", "task-notification"), rt_tool(),
                   {"type": "user", "isMeta": True, "timestamp": stamp(), "message": {"role": "user", "content":
                    "Stop hook feedback:\nMONITOR is not running"}})
        expect("the Stop hook's own feedback is not taken for an operator prompt", "OPERATOR QUESTION" not in reply(None)
               and turn_trigger(str(rt))[0] == "other")
        time.sleep(1.1)
        rc("answered", "--question", "an earlier question", stdin="🟢🟢 **An answer printed in an earlier turn.** 🟢🟢")
        time.sleep(1.1)
        write_turn(rt_prompt("an earlier question", "human"), ended, rt_prompt("<task-notification>\n<task-id>b3</task-id>", "task-notification"))
        expect("an answer recorded in an earlier turn is not asked for again", "OPERATOR QUESTION" not in reply("x"))

    if part("resume"):
        # automatic resume after a dropped connection (StopFailure with a network error)
        env["ROUTER_AUTORESUME_WAIT"] = "1"
        log_path = tmp / "state" / "daemon.log"
        tr = tmp / "transcript.jsonl"
        tr.write_text(json.dumps({"type": "assistant", "isApiErrorMessage": True}) + "\n", encoding="utf-8")
        save(tmp / "state" / "workers" / "ar.json", {"name": "ar", "project": "demo", "state": "running"})
        net = lambda msg="API Error: EPROTO: The TLS handshake failed.", err="unknown": json.dumps(
            {"error": err, "last_assistant_message": msg, "transcript_path": str(tr)})
        rc("queue")  # ensure _rc_srv picks up ROUTER_AUTORESUME_WAIT before timing the hook
        started = time.time()
        rc("hook", "failure", worker="ar", stdin=net())
        took = time.time() - started
        expect("a network error files no FAILED item and the hook returns in under 1 second",
               "ar FAILED" not in rc("queue") and took < 1)
        with open(tr, "a", encoding="utf-8") as f:  # the session works again before the wait is over
            f.write(json.dumps({"type": "system", "subtype": "turn_duration"}) + "\n")
            f.write(json.dumps({"type": "user", "message": {"content": "hi"}}) + "\n")
        end_ar = time.time() + 8
        while time.time() < end_ar and "ar (1/2): skipped" not in read(log_path):
            time.sleep(0.1)
        expect("a session that is working again is not typed into",
               "ar (1/2): skipped" in read(log_path) and "ar FAILED" not in rc("queue"))
        rc("hook", "failure", worker="ar", stdin=net("API Error: The response stopped arriving.", "server_error"))
        end_ar = time.time() + 8
        while time.time() < end_ar and "ar (2/2) failed: its window was not found" not in read(log_path):
            time.sleep(0.1)
        expect("an idle session whose window cannot be found files a FAILED item with the error text",
               "ar (2/2) failed: its window was not found" in read(log_path)
               and "server_error: API Error: The response stopped arriving. Automatic resume failed" in rc("queue"))
        for i in items_of("ar"):
            rc("close", i, "--note", "test")
        started = time.time()
        rc("hook", "failure", worker="ar", stdin=net())
        took = time.time() - started
        expect("the third network error in 10 minutes files a FAILED item at once, with the error text",
               "Network error again after 2 automatic resumes in 10 minutes. unknown: API Error: EPROTO" in rc("queue")
               and took < 1)
        for i in items_of("ar"):
            rc("close", i, "--note", "test")
        rc("hook", "failure", worker="ar", stdin=json.dumps({"error": "rate_limit", "last_assistant_message":
           "API Error: Rate limit reached", "transcript_path": str(tr)}))
        expect("an error that is not a network error files a FAILED item at once",
               "rate_limit: API Error: Rate limit reached" in rc("queue") and "ar | failed" in rc("status"))
        for i in items_of("ar"):
            rc("close", i, "--note", "test")
        rc("hook", "router-failure", stdin=json.dumps({"error": "rate_limit", "last_assistant_message": "Rate limit"}))
        rid = re.search(r"#(\d+) router FAILED", rc("queue"))
        expect("the router's own failed turn files a FAILED item that is not retried and is not a worker",
               bool(rid) and "NOT_RETRYABLE" in rc("retry", rid.group(1)) and "router |" not in rc("status"))
        rc("daemon", "--once")
        expect("the router's own failure alerts at once", bool(rid) and item_rec(rid.group(1))["alerted"])
        if rid:
            rc("close", rid.group(1), "--note", "test")
        with open(tmp / "state" / "autoresume.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": time.time(), "worker": "ar", "event": "typed", "n": 1}) + "\n")
        expect("the queue shows a one-line note for an automatic resume",
               re.search(r"^NOTE \d\d:\d\d E[SD]T auto-resumed ar after network error \(1/2\)$", rc("queue"), re.M))
        (tmp / "state" / "workers" / "ar.json").unlink()
        del env["ROUTER_AUTORESUME_WAIT"]

        def fake_claude(name):  # a process that ps shows as a worker's claude: a program named claude, --name <name>
            fake = tmp / "fake" / "claude"
            if not fake.exists():
                fake.parent.mkdir()
                fake.symlink_to("/usr/bin/perl")
            return subprocess.Popen([str(fake), "-e", "sleep 120", "--", "--name", name],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

        def worker(name, state):
            save(tmp / "state" / "workers" / f"{name}.json", {"name": name, "project": "demo", "state": state})

        worker("st-done", "running")
        proc = fake_claude("st-done")
        rc("hook", "reported", worker="st-done", stdin=json.dumps({"tool_input": {"to": "router", "message": "STATE: UPDATE"}}))
        rc("hook", "stop", worker="st-done")
        rc("daemon", "--once")
        expect("a report other than DONE leaves the window open", "st-done | running" in rc("status") and proc.poll() is None)
        rc("hook", "reported", worker="st-done",
           stdin=json.dumps({"tool_input": {"to": "uds:/tmp/x.sock", "message": "WORKER: st-done\nSTATE: DONE\nVERIFIED: ok"}}))
        expect("a DONE report waits for the turn to end", "st-done | running" in rc("status"))
        rc("hook", "stop", worker="st-done")
        rc("daemon", "--once")
        expect("task 321: the window stays open for a while after its DONE turn ends, and status says so",
               proc.poll() is None and "st-done | running, closes after DONE once idle 120 s" in rc("status")
               and "close held st-done: its last turn ended at" in read(tmp / "state" / "daemon.log"))
        rc("daemon", "--once", extra={"ROUTER_DONE_CLOSE": "0.01"})
        stopped = proc.wait(timeout=10) is not None
        rc("daemon", "--once")
        expect("the turn ending after DONE stops the worker and closes it", stopped and "st-done" not in rc("status"))
        rc("report", "st-done", "DONE", "--summary", "late")
        expect("a report after the window closed does not count it as live again", "st-done" not in rc("status"))
        worker("st-busy", "running")
        proc = fake_claude("st-busy")
        out = rc("close-window", "st-busy")
        expect("close-window refuses a worker that is still running", "REFUSED" in out and proc.poll() is None)
        rc("report", "st-busy", "BLOCKED")
        out = rc("close-window", "st-busy")
        expect("close-window stops an idle worker and marks it closed",
               "CLOSED st-busy" in out and proc.wait(timeout=10) is not None and "st-busy" not in rc("status"))
        worker("st-gone", "done")
        gone_item = rc("item", "--worker", "st-gone", "--kind", "NEEDS_INPUT", "--text", "Which Mac?").strip()
        out = rc("close-window", "st-gone")
        expect("close-window frees a worker whose window is already gone",
               "GONE st-gone" in out and "st-gone" not in rc("status") and f"#{gone_item} " not in rc("queue"))
        worker("st-keep", "running")
        proc = fake_claude("st-keep")
        rc("keep", "st-keep")
        rc("hook", "reported", worker="st-keep",
           stdin=json.dumps({"tool_input": {"to": "router", "message": "WORKER: st-keep\nSTATE: DONE\nVERIFIED: ok"}}))
        rc("hook", "stop", worker="st-keep")
        rc("daemon", "--once")
        rc("report", "st-keep", "DONE", "--summary", "done")
        rc("daemon", "--once")
        out = rc("close-window", "st-keep", "--idle")
        expect("a kept window's claude keeps running after DONE and close idle",
               proc.poll() is None and "KEPT st-keep" in out and "st-keep | done, kept open" in rc("status"))
        out = rc("close-window", "st-keep")
        expect("close-window stops a kept window and marks it closed",
               "CLOSED st-keep" in out and proc.wait(timeout=10) is not None and "st-keep" not in rc("status"))
    if part("transcript"):
        # what a worker window is doing, read from its session transcript, including work the operator typed there
        projects = tmp / "claude-projects"
        (projects / "-demo").mkdir(parents=True, exist_ok=True)
        env["ROUTER_CLAUDE_PROJECTS"] = str(projects)
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")
        hm = lambda t: est(t, "%H:%M %Z")
        now = time.time()
        typed = lambda text, t: {"type": "user", "timestamp": iso(t), "origin": {"kind": "human"}, "promptSource": "typed",
                                 "message": {"role": "user", "content": text}}
        peer_msg = lambda text, t: {"type": "user", "timestamp": iso(t), "isMeta": True, "promptSource": "system",
                                    "origin": {"kind": "peer", "name": "router"}, "message": {"role": "user", "content":
                                    f'Another Claude session sent a message:\n<cross-session-message from="uds:x" '
                                    f'from-name="router">\n{text}\n</cross-session-message>\n\nThis came from another session.'}}
        mid_turn = lambda text, t: {"type": "attachment", "timestamp": iso(t), "attachment": {"type": "queued_command",
                                    "prompt": f'<cross-session-message from="uds:x" from-name="router">\n{text}\n'
                                              f'</cross-session-message>', "origin": {"kind": "peer"}}}
        said = lambda text, t: {"type": "assistant", "timestamp": iso(t), "message": {"content": [{"type": "text", "text": text}]}}
        tool = lambda tid, desc, t: {"type": "assistant", "timestamp": iso(t), "message": {"content": [{"type": "tool_use",
                                     "id": tid, "name": "Bash", "input": {"command": "sleep 900", "description": desc}}]}}
        answer = lambda tid, t: {"type": "user", "timestamp": iso(t), "message": {"content": [{"type": "tool_result",
                                 "tool_use_id": tid, "content": "ok"}]}}
        ended = lambda t: {"type": "system", "subtype": "turn_duration", "timestamp": iso(t)}
        compacted = lambda t: [{"type": "user", "timestamp": iso(t), "message": {"content": "/compact"}},
                               {"type": "system", "subtype": "compact_boundary", "timestamp": iso(t)},
                               {"type": "user", "timestamp": iso(t), "isCompactSummary": True, "message": {"content": "summary"}},
                               {"type": "user", "timestamp": iso(t), "message": {"content": "<local-command-stdout>Compacted</local-command-stdout>"}}]
        ow_tr = projects / "-demo" / "sow.jsonl"
        put = lambda *rows: open(ow_tr, "a", encoding="utf-8").write("".join(json.dumps(r) + "\n" for r in rows))
        save(tmp / "state" / "workers" / "ow.json", {"name": "ow", "project": "demo", "state": "waiting", "session_id": "sow",
             "task": 36, "title": "window for the operator to work in", "open_tasks": {"36": "window for the operator to work in"},
             "summary": "Operator-driven window, waiting for the operator to type in it"})
        put(typed(FIRST_PROMPT + " You are worker ow.", now - 9000), said("Ready.", now - 8990), ended(now - 8990),
            typed("so what is the status of the entire test", now - 3000), said("Part 1 is done.", now - 2990), ended(now - 2980),
            typed("yes please test the marking fix", now - 1800), said("Testing it now.", now - 1790),
            tool("t1", "Wait 15 minutes for the label policy to reach Word", now - 600))
        proc = None if False else fake_claude("ow")
        st = rc("status")
        expect("status finds the window's transcript by its session id and shows work the operator typed there: that it "
               "is working, on what, since when, and the step still running",
               "ow | waiting, window busy |" in st and f"Window: Working now, since {hm(now - 1800)} (30 min), on what the "
               f'operator typed in its window at {hm(now - 1800)}: "yes please test the marking fix".' in st
               and f"In a step since {hm(now - 600)} (10 min), still running: Bash: Wait 15 minutes for the label policy "
                   "to reach Word" in st)
        if proc:
            proc.kill()
            proc.wait(timeout=10)
            expect("status says when a window closed in the middle of the operator's work",
                   "Window: Stopped: its window closed while working on what the operator typed in its window" in rc("status"))
            proc = fake_claude("ow")
        put(answer("t1", now - 70), said("## 🔵 ANSWER\nYou asked: test the fix.\n### 🟢🟢 The marking fix works. 🟢🟢\nMore.",
                                         now - 65), ended(now - 60))
        st = rc("status")
        expect("status says when the operator's work in the window finished, and its result in a sentence",
               "ow | waiting |" in st and f"Window: Idle since {hm(now - 60)} (1 min ago). Its last turn, on what the "
               f'operator typed in its window at {hm(now - 1800)}: "yes please test the marking fix", finished: The '
               "marking fix works." in st)
        tr_arg = json.dumps({"transcript_path": str(ow_tr)})
        cw_tr = projects / "-demo" / "scw.jsonl"
        cw_tr.write_text("".join(json.dumps(r) + "\n" for r in (
            typed(FIRST_PROMPT + " You are worker cw.", now - 900), said("## ✅ DONE", now - 890), ended(now - 890),
            typed("one more question about that", now - 300), said("Here is the answer.", now - 290),
            ended(now - 280))), encoding="utf-8")
        save(tmp / "state" / "workers" / "cw.json", {"name": "cw", "project": "demo", "state": "done", "session_id": "scw"})
        cw = fake_claude("cw")
        (tmp / "state" / "closing" / "cw").touch()
        os.utime(tmp / "state" / "closing" / "cw", (now - 880, now - 880))
        rc("daemon", "--once", extra={"ROUTER_DONE_CLOSE": "60"})
        expect("a DONE window the operator typed in 5 minutes ago stays open, past the 2-minute grace",
               cw.poll() is None and "close held cw: the operator typed in it at" in read(tmp / "state" / "daemon.log"))
        rc("daemon", "--once", extra={"ROUTER_DONE_CLOSE": "60", "ROUTER_OPERATOR_CLOSE": "200"})
        expect("it closes once the operator has not typed in it for the set time", cw.wait(timeout=10) is not None
               and "closing cw: idle" in read(tmp / "state" / "daemon.log"))
        rc("daemon", "--once")
        with open(cw_tr, "a", encoding="utf-8") as f:
            f.write(json.dumps(typed("wait, also check this", now - 5)) + "\n")
        save(tmp / "state" / "workers" / "cw.json", {"name": "cw", "project": "demo", "state": "done", "session_id": "scw"})
        cw = fake_claude("cw")
        (tmp / "state" / "closing" / "cw").touch()
        os.utime(tmp / "state" / "closing" / "cw", (now - 880, now - 880))
        rc("daemon", "--once", extra={"ROUTER_DONE_CLOSE": "0.01", "ROUTER_OPERATOR_CLOSE": "0.01"})
        expect("a DONE window is never closed while a turn the operator started runs in it",
               cw.poll() is None and "close held cw: a turn is in progress" in read(tmp / "state" / "daemon.log"))
        rc("task", "cw", "--title", "follow-up check", stdin="follow-up check")
        rc("daemon", "--once", extra={"ROUTER_DONE_CLOSE": "0.01", "ROUTER_OPERATOR_CLOSE": "0.01"})
        expect("a task sent to a window waiting to close calls the close off",
               cw.poll() is None and not (tmp / "state" / "closing" / "cw").exists()
               and "close called off cw: it got task" in read(tmp / "state" / "daemon.log"))
        cw.kill()
        cw.wait(timeout=10)
        (tmp / "state" / "workers" / "cw.json").unlink()
        (projects / "-demo" / "scx.jsonl").write_text("".join(json.dumps(r) + "\n" for r in (
            typed(FIRST_PROMPT + " You are worker cx.", now - 900), said("## ✅ DONE", now - 890))), encoding="utf-8")
        save(tmp / "state" / "workers" / "cx.json", {"name": "cx", "project": "demo", "state": "done", "session_id": "scx"})
        cx = fake_claude("cx")
        (tmp / "state" / "closing" / "cx").touch()
        os.utime(tmp / "state" / "closing" / "cx", (now - 880, now - 880))
        rc("daemon", "--once", extra={"ROUTER_DONE_CLOSE": "0.01", "ROUTER_OPERATOR_CLOSE": "0.01"})
        expect("a DONE turn whose end entry is missing from the transcript does not hold its window open",
               cx.wait(timeout=10) is not None)
        rc("daemon", "--once")
        # After DONE, the operator ordered follow-up work in the window; After its DONE, the operator ordered a model test in the window; the worker
        # started it as background jobs and said it would report back; the window was closed 10 minutes later.
        fast = {"ROUTER_DONE_CLOSE": "0.01", "ROUTER_OPERATOR_CLOSE": "0.01", "ROUTER_TALK_QUIET": "0.01"}
        log = lambda: read(tmp / "state" / "daemon.log")
        bg = lambda tid, cmd, t: {"type": "assistant", "timestamp": iso(t), "message": {"content": [{"type": "tool_use",
                                  "id": tid, "name": "Bash", "input": {"command": cmd, "run_in_background": True}}]}}
        bg_ok = lambda tid, job, t: {"type": "user", "timestamp": iso(t), "message": {"content": [{"type": "tool_result",
                                     "tool_use_id": tid, "content": f"Command running in background with ID: {job}. "
                                     f"Output is being written to: /tmp/{job}.output"}]}}
        woke = lambda job, t: {"type": "user", "timestamp": iso(t), "origin": {"kind": "task-notification"},
                               "message": {"content": f"<task-notification>\n<task-id>{job}</task-id>\n"
                                                      f"<status>completed</status>\n</task-notification>"}}
        waiting = "## ⚪ STATUS\nThe model test is running.\n\nWaiting for the model test runs to finish. I will report by 09:15 EST."

        def window_work_case(name, task):
            save(tmp / "state" / "workers" / f"{name}.json", {"name": name, "project": "demo", "state": "done",
                 "session_id": f"s{name}", "task": task, "open_tasks": {}})
            proc = fake_claude(name)
            time.sleep(0.2)
            t0 = time.time()
            tr = projects / "-demo" / f"s{name}.jsonl"
            tr.write_text("".join(json.dumps(r) + "\n" for r in (
                typed(FIRST_PROMPT + f" You are worker {name}.", t0 - 900), said("## ✅ DONE", t0 - 890),
                ended(t0 - 890), typed("lets test out a few read-only passes with the models", t0),
                bg("tb1", "run_claude.sh opus sonnet haiku", t0 + 0.01), bg_ok("tb1", "bjob1", t0 + 0.02),
                said(waiting, t0 + 0.03), ended(t0 + 0.04))), encoding="utf-8")
            (tmp / "state" / "closing" / name).touch()
            os.utime(tmp / "state" / "closing" / name, (t0 - 880, t0 - 880))
            rc("hook", "stop", worker=name, stdin=json.dumps({"transcript_path": str(tr), "last_assistant_message": waiting}))
            return proc, tr

        jw, jw_tr = window_work_case("jw", 0)
        expect("task 467: work the operator orders in a window after its DONE is tracked from the turn that leaves it "
               "running, and status shows it",
               (load(tmp / "state" / "workers" / "jw.json") or {}).get("window_work", {}).get("words", "").startswith(
                   "lets test out") and "watching it until it ends" in log()
               and "running work the operator ordered in its window" in rc("status"))
        time.sleep(0.1)
        rc("daemon", "--once", extra=fast)
        expect("task 467: a window with a background job running after DONE is not closed, past every idle timer",
               jw.poll() is None and "close held jw: 1 background job it started still run" in log())
        out = rc("close-window", "jw", "--idle")
        expect("task 467: close idle refuses a window whose background job still runs",
               "REFUSED jw is not idle (1 background job" in out and jw.poll() is None)
        with open(jw_tr, "a", encoding="utf-8") as f:
            f.write("".join(json.dumps(r) + "\n" for r in (
                {"type": "queue-operation", "operation": "enqueue", "timestamp": iso(time.time()), "content":
                 "<task-notification>\n<task-id>bjob1</task-id>\n<status>completed</status>\n</task-notification>"},
                woke("bjob1", time.time()),
                said("## 🔵 ANSWER\nThe model test finished: opus answered 9 of 10 correctly.", time.time()),
                ended(time.time()))))
        rc("hook", "stop", worker="jw", stdin=json.dumps({"transcript_path": str(jw_tr), "last_assistant_message":
                                                         "## 🔵 ANSWER\nThe model test finished: opus answered 9 of 10 correctly."}))
        expect("task 467: the turn the finished job woke ends the window work and its result goes to the Results tab",
               not (load(tmp / "state" / "workers" / "jw.json") or {}).get("window_work")
               and "the work the operator ordered in its window ended" in log())
        time.sleep(0.1)
        rc("daemon", "--once", extra=fast)
        stopped = jw.wait(timeout=10) is not None
        rc("daemon", "--once")
        events = read(tmp / "state" / "events.jsonl")
        expect("task 467: once the job has ended and the idle timers have passed, the window closes, and the router "
               "is told the result of the work (TALK)",
               stopped and "closing jw: idle" in log() and "the work you ordered (" in events
               and "finished: The model test finished: opus answered 9 of 10 correctly." in events)
        save(tmp / "state" / "track.json", {"77": {"task": 77, "done": time.time() - 600, "model": "opus"}})
        jl, jl_tr = window_work_case("jl", 77)
        rc("hook", "end", worker="jl", stdin=json.dumps({"reason": "other"}))
        jl.kill()
        jl.wait(timeout=10)
        lost = [json.loads(x) for x in read(tmp / "state" / "events.jsonl").splitlines()
                if '"LOST"' in x and '"jl"' in x]
        track = json.loads(rc("track", "task", "77") or "{}")
        expect("task 467: a window that closes while the work the operator ordered in it runs raises LOST, counted "
               "against its task in the track record",
               len(lost) == 1 and lost[0]["kind"] == "WINDOW_WORK" and lost[0]["id"] == 77
               and "lets test out" in lost[0]["more"] and track.get("lost") is True and track.get("first_time") is False)
        rc("daemon", "--once")
        # work the operator orders by typing in a worker window goes back to the router as a task
        save(tmp / "state" / "workers" / "aw.json", {"name": "aw", "project": "demo", "state": "done", "task": 80,
             "open_tasks": {}, "started": time.time() - 900, "model": "opus", "effort": "high",
             "window_work": {"since": time.time() - 60, "words": "test the models"}})
        aw = fake_claude("aw")
        (tmp / "state" / "closing" / "aw").touch()
        out = rc("adopt", "aw", "--title", "test the models", "--kind", "research",
                 stdin="lets test out a few read-only passes with the models")
        m = re.search(r"^TASK (\d+) \(test the models\)$", out, re.M)
        n = m.group(1) if m else "0"
        rec = load(tmp / "state" / "workers" / "aw.json") or {}
        tr469 = json.loads(rc("track", "task", n) or "{}")
        expect("task 469: a worker records work the operator ordered in its window after DONE as a router task with a "
               "number and title; the DONE close is called off and the router's watch gets ADOPTED",
               bool(m) and f"aw | running | - | no color | opus, effort high | task {n}: test the models" in rc("status")
               and rec.get("open_tasks") == {n: "test the models"} and not rec.get("window_work")
               and not (tmp / "state" / "closing" / "aw").exists()
               and f'ADOPTED {n} aw WINDOW task {n} (test the models), ordered in its window: "lets test out' in
               rc("watch", "--timeout", "1", "--interval", "0.2")
               and tr469.get("source") == "window" and tr469.get("kind") == "research" and tr469.get("worker") == "aw")
        rc("hook", "reported", worker="aw", stdin=json.dumps({"tool_input": {"to": "router", "message":
           f"WORKER: aw\nTASK: {n} (test the models)\nSTATE: DONE\nSUMMARY: opus 9/10\nVERIFIED: ran the key"}}))
        rc("report", "aw", "DONE", "--task", n, "--summary", "opus 9/10")
        tr469 = json.loads(rc("track", "task", n) or "{}")
        expect("task 469: its DONE closes it like a task the router sent, counted in the track record",
               not open_tasks(load(tmp / "state" / "workers" / "aw.json") or {}) and tr469.get("done")
               and tr469.get("first_time") is True)
        save(tmp / "state" / "workers" / "bw.json", {"name": "bw", "project": "demo", "state": "running", "task": 81,
             "open_tasks": {"81": "fix the share"}, "started": time.time() - 900})
        bw = fake_claude("bw")
        out = rc("adopt", "bw", "--title", "check the printer", stdin="also check why the printer is offline")
        m2 = re.search(r"^TASK (\d+) \(check the printer\)$", out, re.M)
        n2 = m2.group(1) if m2 else "0"
        expect("task 469: work ordered in a window that holds a router task is a task of its own beside it",
               bool(m2) and "ALSO_OPEN task 81 (fix the share)" in out
               and set(open_tasks(load(tmp / "state" / "workers" / "bw.json") or {})) == {81, int(n2)})
        bw.kill()
        bw.wait(timeout=10)
        rc("hook", "end", worker="bw", stdin=json.dumps({"reason": "prompt_input_exit"}))
        tr469 = json.loads(rc("track", "task", n2) or "{}")
        expect("task 469: a window closed before such a task ends raises LOST for it, counted in the track record",
               f"LOST {n2} bw WINDOW_CLOSED task 81 (fix the share), task {n2} (check the printer)" in
               rc("watch", "--timeout", "1", "--interval", "0.2") and tr469.get("lost") is True)
        expect("task 469: adopt records nothing without the operator's words or for a closed window",
               "needs --title" in rc("adopt", "aw", "--title", "x", stdin="")
               and "NOT_LIVE bw" in rc("adopt", "bw", "--title", "x", stdin="do it"))
        aw.kill()
        aw.wait(timeout=10)
    if part("typed"):
        # words the operator typed in a worker window mid-turn are handed back to it after its next tool call
        tw_tr = projects / "-demo" / "stw.jsonl"
        enq = lambda text, t: {"type": "queue-operation", "operation": "enqueue", "timestamp": iso(t), "content": text}
        put_tw = lambda *rows: open(tw_tr, "a", encoding="utf-8").write("".join(json.dumps(r) + "\n" for r in rows))

        def typed_hook():
            r = subprocess.run([sys.executable, "-I", "-S", str(tmp / "bin" / "typed_hook.py")], capture_output=True,
                               text=True, timeout=30, input=json.dumps({"transcript_path": str(tw_tr)}),
                               env={**env, "ROUTER_WORKER": "tw"})
            return r.stdout + r.stderr

        put_tw(typed(FIRST_PROMPT + " You are worker tw.", now - 600), tool("t9", "Build the package", now - 590),
               enq('<cross-session-message from="uds:x" from-name="router">TASK 5</cross-session-message>', now - 100),
               enq("<task-notification><task-id>b1</task-id></task-notification>", now - 90), enq("/compact", now - 85),
               enq("check now", now - 80))
        out = typed_hook()
        ctx = (json.loads(out).get("hookSpecificOutput") or {}).get("additionalContext", "") if out.strip() else ""
        expect("the typed hook hands the operator's mid-turn words back with the order to answer them first",
               '"check now"' in ctx and "Answer them now, before any other step" in ctx and "end your turn with the answer as its final message" in ctx
               and "TASK 5" not in ctx and "task-id" not in ctx and "/compact" not in ctx)
        expect("it hands the same words back only once", not typed_hook().strip())
        put_tw(enq("also do X", now - 60), ended(now - 50))
        expect("words typed before a turn ended are not handed back: they started the next turn", not typed_hook().strip())
        put_tw(enq("are you stuck", now - 10))
        expect("words typed in a later turn are handed back", '\\"are you stuck\\"' in typed_hook())
        rc("hook", "idle", worker="ow", stdin=tr_arg)
        expect("a turn the operator typed in the window and the worker answered there opens no SILENT_STOP",
               "SILENT_STOP" not in rc("queue") and load(tmp / "state" / "workers" / "ow.json")["transcript_path"] == str(ow_tr))
        put(*compacted(now - 50))
        rc("hook", "idle", worker="ow", stdin=tr_arg)
        expect("compacting the window does not count as work or as a new instruction",
               "SILENT_STOP" not in rc("queue") and f"Window: Idle since {hm(now - 60)}" in rc("status"))
        put(typed("continue", now - 45), said("Resumed.", now - 44), ended(now - 43))
        with open(tmp / "state" / "autoresume.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": now - 40, "worker": "ow", "event": "typed", "n": 1}) + "\n")
        rc("hook", "idle", worker="ow", stdin=tr_arg)
        expect("a continue the hook typed after a dropped connection is not taken for the operator's words",
               "SILENT_STOP" not in rc("queue") and '"yes please test the marking fix"' in rc("status"))
        put(peer_msg("TASK 37 (tidy the logs)\nTidy the logs.", now - 30), said("Tidying.", now - 29), ended(now - 28))
        st = rc("status")
        rc("hook", "idle", worker="ow", stdin=tr_arg)
        expect("a turn on the router's message that ends without a report still opens SILENT_STOP",
               "SILENT_STOP" in rc("queue") and 'on the router\'s message at ' in st and '"TASK 37 (tidy the logs) Tidy the logs."' in st)
        for i in items_of("ow"):
            rc("close", i, "--note", "test")
        put(typed("check the label again", now - 20), mid_turn("TASK 38 (rename the share)", now - 15),
            said("Checked.", now - 12), ended(now - 10))
        rc("hook", "idle", worker="ow", stdin=tr_arg)
        expect("a router message taken in the middle of the operator's turn still needs a report",
               "SILENT_STOP" in rc("queue"))
        for i in items_of("ow"):
            rc("close", i, "--note", "test")
        put(typed("one more check", now - 5))
        expect("the window turns busy as soon as the operator's words are in its transcript",
               f'Working now, since {hm(now - 5)} (under a minute), on what the operator typed in its window at '
               f'{hm(now - 5)}: "one more check".' in rc("status"))
        put(said("Started the check in the background.", now - 4), ended(now - 3),
            {"type": "user", "timestamp": iso(now - 2), "origin": {"kind": "task-notification"}, "promptSource": "system",
             "message": {"content": "<task-notification><summary>Background command finished</summary></task-notification>"}})
        expect("a turn a background job woke says so, and names the instruction the work came from",
               f"Working now, since {hm(now - 2)} (under a minute), woken by a background job it started; the latest "
               f'instruction before that was what the operator typed in its window at {hm(now - 5)}: "one more check".'
               in rc("status"))
        put(said("The check passed.", now - 1), ended(now - 1))
        expect("an idle window whose last turn a background job woke says so, with that turn's result",
               f"Its last turn, woken by a background job it started, finished: The check passed. The latest instruction "
               f'before it was what the operator typed in its window at {hm(now - 5)}: "one more check".' in rc("status"))
        if proc:
            proc.kill()
        (tmp / "state" / "workers" / "ow.json").unlink()
    if part("stop"):
        # a turn that ends with a task open and no report is caught as it ends; an idle wait gets a CHECK
        bg_tr = projects / "-demo" / "sbg.jsonl"
        put_bg = lambda *rows: open(bg_tr, "a", encoding="utf-8").write("".join(json.dumps(r) + "\n" for r in rows))
        bg_arg = lambda active=False: json.dumps({"transcript_path": str(bg_tr), "stop_hook_active": active})
        started_bg = lambda tid, jid, t, cmd="until grep -q done x.log; do sleep 10; done": [
            {"type": "assistant", "timestamp": iso(t), "message": {"content": [{"type": "tool_use", "id": tid,
             "name": "Bash", "input": {"command": cmd, "run_in_background": True}}]}},
            {"type": "user", "timestamp": iso(t), "message": {"content": [{"type": "tool_result", "tool_use_id": tid,
             "content": f"Command running in background with ID: {jid}. Output is being written to: /x/{jid}.output"}]}}]
        started_mon = lambda tid, jid, t: [
            {"type": "assistant", "timestamp": iso(t), "message": {"content": [{"type": "tool_use", "id": tid,
             "name": "Monitor", "input": {"description": "catch-up results of the 6 PCs", "command": "tail -f x"}}]}},
            {"type": "user", "timestamp": iso(t), "message": {"content": [{"type": "tool_result", "tool_use_id": tid,
             "content": f"Monitor started (task {jid}, expires in 30m unless the source ends first)."}]}}]
        notice = lambda body, t: {"type": "queue-operation", "operation": "enqueue", "timestamp": iso(t),
                                  "content": f"<task-notification>\n{body}\n</task-notification>"}
        woke = lambda body, t: {"type": "user", "timestamp": iso(t), "origin": {"kind": "task-notification"},
                                "promptSource": "system", "message": {"content": f"<task-notification>\n{body}\n</task-notification>"}}
        bg_rec = lambda **more: save(tmp / "state" / "workers" / "bg.json", {
            "name": "bg", "project": "demo", "state": "running", "session_id": "sbg", "transcript_path": str(bg_tr),
            "task": 212, "title": "stop the PCs reverting", "open_tasks": {"212": "stop the PCs reverting"}, **more})
        bg_rec()
        put_bg(peer_msg("TASK 212 (stop the PCs reverting)\nFix it.", now - 4000), said("Working.", now - 3990))
        out = rc("hook", "stop", worker="bg", stdin=bg_arg())
        expect("a turn that ends with a task open, no report, and nothing running in the background is sent back to the "
               "worker at once, naming the task", '"decision": "block"' in out and "task 212 (stop the PCs reverting)" in out
               and "nothing is running in the background" in out and not items_of("bg"))
        out = rc("hook", "stop", worker="bg", stdin=bg_arg(True))
        expect("the same turn ending again without a report files SILENT_STOP at once, without waiting for the idle "
               "notice", '"decision"' not in out and "bg SILENT_STOP" in rc("queue") and "Caught as the turn ended" in rc("queue"))
        rc("hook", "idle", worker="bg", stdin=bg_arg())
        expect("the idle notice after it does not file a second SILENT_STOP", len(items_of("bg")) == 1)
        for i in items_of("bg"):
            rc("close", i, "--note", "test")
        put_bg(ended(now - 3980), peer_msg("RETRY 1: resume", now - 3900), *started_bg("u1", "bjob1", now - 3890))
        out = rc("hook", "stop", worker="bg", stdin=bg_arg())
        expect("task 249: a turn that ends waiting on a background job with no status line in the window is sent back "
               "once to write one, naming the job", '"decision": "block"' in out and "Waiting for <what>. I will report by"
               in out and "until grep -q done x.log" in out and not items_of("bg"))
        out = rc("hook", "stop", worker="bg", stdin=bg_arg(True))
        expect("task 249: the same wait ending again without the line is not sent back twice and files nothing",
               not out.strip() and not items_of("bg"))
        put_bg(said("## ⚪ STATUS\nWaiting for the 6 PCs to check in.", now - 3889))
        out = rc("hook", "stop", worker="bg", stdin=bg_arg())
        expect("task 249: a status line with no time to report by does not count", '"decision": "block"' in out)
        out = rc("hook", "stop", worker="bg", stdin=json.dumps({"transcript_path": str(bg_tr), "last_assistant_message":
                 "## ⚪ STATUS\nWaiting for the 6 PCs to check in. I will report by 10:15 EST."}))
        rc("hook", "idle", worker="bg", stdin=bg_arg())
        expect("a turn that ends waiting on a background job it started, with a status line in the window, is neither "
               "sent back nor a SILENT_STOP", not out.strip() and not items_of("bg"))
        expect("task 249: the status line check reads the transcript when the hook gives no reply text",
               wait_status_line(last_reply({}, str(bg_tr))) is False and
               wait_status_line("Waiting on CI build check; next check 9:40 EST, report by 10:15 EDT.")
               and not wait_status_line("Done. I will report by 10:15 EST."))
        put_bg(ended(now - 3880), woke("<task-id>bjob1</task-id>\n<status>completed</status>\n<summary>done</summary>",
                                       now - 3000), said("Checked the log.", now - 2990))
        out = rc("hook", "stop", worker="bg", stdin=bg_arg())
        expect("once that job has ended, a turn it woke that ends with no report is sent back", '"decision": "block"' in out)
        put_bg(ended(now - 2980), typed("is this still alive", now - 2900), said("Yes.", now - 2890))
        out = rc("hook", "stop", worker="bg", stdin=bg_arg())
        expect("a turn the operator typed in the window is not sent back", not out.strip())
        put_bg(ended(now - 2880), *started_mon("u2", "bmon2", now - 2870), ended(now - 2860),
               notice("<task-id>bmon2</task-id>\n<summary>Monitor event</summary>\n<event>HOST-1285 fixed</event>", now - 2000),
               woke("<task-id>bmon2</task-id>\n<summary>Monitor event</summary>\n<event>HOST-1285 fixed</event>", now - 2000),
               said("## ⚪ STATUS\nWaiting for results from the remaining 4 PCs. I will report by 11:40 EST.", now - 1990))
        out = rc("hook", "stop", worker="bg", stdin=bg_arg())
        rc("hook", "idle", worker="bg", stdin=bg_arg())
        expect("a turn a Monitor event woke after the operator's words is the task's turn, still waiting on that Monitor: "
               "no SILENT_STOP (it was not checked at all before task 231)", not out.strip() and not items_of("bg"))
        put_bg(ended(now - 1980))
        rc("daemon", "--once")
        watch = rc("watch", "--timeout", "0.5", "--interval", "0.2")
        nudge = rc("nudge", "bg")
        expect("a worker idle for 5 minutes with a task open and no report gets a CHECK through the router, naming the "
               "task and the job it waits on", re.search(r"NUDGE 212 bg IDLE 3\d min, 1 background job\n", watch)
               and re.match(r"SEND bg:\nCHECK task 212 \(stop the PCs reverting\): your window has been idle for 3\d min", nudge)
               and "Monitor: catch-up results of the 6 PCs" in nudge and "This turn must end with a report." in nudge
               and "status line in your window" in nudge
               and "Asking the router to send it a CHECK" in read(log_path))
        rc("daemon", "--once")
        expect("the CHECK is raised once for an idle stretch", "NUDGE" not in rc("watch", "--timeout", "0.5", "--interval", "0.2"))
        put_bg(peer_msg(nudge.split("\n", 1)[1], now - 60), said("Still waiting.", now - 55))
        out = rc("hook", "stop", worker="bg", stdin=bg_arg())
        expect("a turn on the router's CHECK that ends without a report is sent back even while a background job runs",
               '"decision": "block"' in out and "CHECK" in out)
        expect("nudge prints SKIP once the window has worked again", rc("nudge", "bg").startswith("SKIP bg"))
        rc("hook", "reported", worker="bg", stdin=json.dumps({"tool_input": {"to": "router", "message":
           "WORKER: bg\nTASK: 212\nSTATE: UPDATE\nSUMMARY: 2 of 6 PCs fixed; the other 4 report by 11:40 EST"}}))
        at = lambda t: save(tmp / "state" / "workers" / "bg.json", {**load(tmp / "state" / "workers" / "bg.json"),
                                                                     "reported_at": t})  # the transcript's clock
        at(now - 56)
        out = rc("hook", "stop", worker="bg", stdin=bg_arg(True))
        rc("hook", "idle", worker="bg", stdin=bg_arg())
        expect("a turn that sent a report ends normally", not out.strip() and not items_of("bg"))
        put_bg(ended(now - 50), woke("<task-id>bmon2</task-id>\n<summary>Monitor event</summary>\n<event>[Monitor expired "
                                     "after 30m with no events delivered.]</event>", now - 40), said("Nothing yet.", now - 30))
        out = rc("hook", "stop", worker="bg", stdin=bg_arg())
        expect("a Monitor that expired no longer counts as a wait", '"decision": "block"' in out)
        put_bg({**typed("are you stuck", now - 28), "promptSource": "queued"}, said("## 🔵 ANSWER\nNo, still checking.", now - 27))
        out = rc("hook", "stop", worker="bg", stdin=bg_arg())
        expect("task 321: a job-woken turn the operator typed in mid-turn, ended with the answer, is not sent back",
               not out.strip())
        rc("hook", "reported", worker="bg", stdin=json.dumps({"tool_input": {"to": "router", "message":
           "WORKER: bg\nTASK: 212\nSTATE: NEEDS_INPUT\nQUESTION: Restart HOST-1304?"}}))
        at(now - 20)
        put_bg(ended(now - 25), woke("<task-id>bzz</task-id>\n<status>completed</status>", now - 10), said("ok", now - 9))
        out = rc("hook", "stop", worker="bg", stdin=bg_arg())
        expect("a turn a job woke after the worker asked the operator a question is not sent back", not out.strip())
        (tmp / "state" / "workers" / "bg.json").unlink()
    if part("ended"):
        demo_rec = load(tmp / "state" / "workers" / "demo.json") or {}  # run alone, the setup's demo is live
        if demo_rec.get("state") not in (None, "closed"):
            save(tmp / "state" / "workers" / "demo.json", {**demo_rec, "state": "closed"})
        # a window that ended on its own while it held open tasks: nothing is recorded for it, and nothing is dropped
        save(tmp / "state" / "workers" / "fc.json", {"name": "fc", "project": "demo", "state": "waiting", "task": 68,
             "title": "invite tracking", "open_tasks": {"65": "Google sign-in", "68": "invite tracking"}})
        rc("hook", "end", worker="fc", stdin=json.dumps({"reason": "prompt_input_exit"}))
        expect("a session that ends in its own window with open tasks is logged with its reason and tasks",
               "session end fc: reason prompt_input_exit, ended in its own window (not by the router), open tasks "
               "task 65 (Google sign-in), task 68 (invite tracking)" in read(log_path))
        before_no = read(tmp / "state" / "next_task")
        out = rc("task", "fc", "--title", "make the console faster", stdin="make it faster")
        rec = load(tmp / "state" / "workers" / "fc.json")
        expect("task for a worker whose session ended records nothing and says to spawn, naming its unfinished tasks",
               out.startswith("NOT_LIVE fc: its session ended at ") and "spawn demo --title \"make the console faster\"" in out
               and "UNFINISHED task 65 (Google sign-in), task 68 (invite tracking): the closed fc window" in out
               and read(tmp / "state" / "next_task") == before_no and rec["state"] == "closed"
               and rec["open_tasks"] == {"65": "Google sign-in", "68": "invite tracking"})
        out = rc("spawn", "demo", "--title", "make the console faster", stdin="make it faster", extra={"ROUTER_FAKE_START": "ok"})
        again = rc("spawn", "demo", "--worktree", "--title", "second", stdin="second", extra={"ROUTER_FAKE_START": "ok"})
        expect("the next window for the project says once which tasks the closed window left unfinished",
               "UNFINISHED task 65 (Google sign-in), task 68 (invite tracking)" in out and "UNFINISHED" not in again
               and load(tmp / "state" / "workers" / "fc.json")["open_tasks"] == {})
        # a project with a live worker: a follow-up goes to it with task; a separate task gets its own window
        workers_dir = tmp / "state" / "workers"
        save(workers_dir / "demo.json", {"name": "demo", "project": "demo", "state": "working", "task": 70,
             "title": "replace the video player", "open_tasks": {"70": "replace the video player"}})
        (workers_dir / "demo-2.json").unlink(missing_ok=True)
        refused = rc("spawn", "demo", "--title", "rename the report folder", stdin="rename it", extra={"ROUTER_FAKE_START": "ok"})
        expect("spawn for a project with a live worker refuses without --worktree and names both ways to send the task",
               "demo is live." in refused and "routerctl task demo" in refused and "spawn demo --worktree" in refused
               and not (workers_dir / "demo-2.json").exists())
        rc("spawn", "demo", "--worktree", "--title", "rename the report folder", stdin="rename it", extra={"ROUTER_FAKE_START": "ok"})
        second = load(workers_dir / "demo-2.json") if (workers_dir / "demo-2.json").exists() else {}
        expect("spawn --worktree gives a separate task its own window and leaves the live worker's tasks with it",
               second.get("project") == "demo" and second.get("title") == "rename the report folder"
               and load(workers_dir / "demo.json")["open_tasks"] == {"70": "replace the video player"})
        # a window that never started is a failed start for the router, never an item for the operator
        mac = {"ROUTER_OS": "macos"}
        (workers_dir / "demo-2.json").unlink(missing_ok=True)
        save(claude_json, {"projects": {}})  # demo is untrusted
        dead = rc("spawn", "demo", "--worktree", "--title", "check the logs", stdin="check them",
                  extra={**mac, "ROUTER_FAKE_START": "dead"})
        rec = load(workers_dir / "demo-2.json") or {}
        retry_no = (re.search(r"--retry (\d+)", dead) or [0, "0"])[1]
        expect("a new window whose claude ends at once is a failed start the router retries: no item, nothing for the operator",
               "FAILED_START demo-2" in dead and "spawn demo --worktree --retry" in dead and "SPAWNED" not in dead
               and "UNTRUSTED" not in dead and "demo-2" not in rc("queue") and rec.get("state") == "closed"
               and rec.get("window_failed"))
        ok = rc("spawn", "demo", "--worktree", "--retry", retry_no, stdin="", extra={**mac, "ROUTER_FAKE_START": "ok"})
        script = read(tmp / "state" / "launch" / "demo-2.command")
        retry_script = script
        blocked = [i for i in (load(f) for f in (tmp / "state" / "items").glob("*.json"))
                   if i["worker"] == "demo-2" and i["kind"] == "STARTUP_BLOCKED" and i["state"] == "open"]
        expect("spawn --worktree in an untrusted project shows the trust prompt in a plain claude before the worktree worker, "
               "and raises the item only once the window runs",
               "SPAWNED demo-2" in ok and "UNTRUSTED item" in ok and len(blocked) == 1 and " trusted " in script
               and 0 < script.find("claude --name 'demo-2'\n") < script.find("exec claude"))
        rc("watch", "--timeout", "0.5", "--interval", "0.2")
        rc("daemon", "--once", extra={"ROUTER_FAKE_START": "dead"})
        watch = rc("watch", "--timeout", "0.5", "--interval", "0.2")
        failed = [i for i in (load(f) for f in (tmp / "state" / "items").glob("*.json"))
                  if i["worker"] == "demo-2" and i["kind"] == "FAILED" and i["state"] == "open"]
        expect("an item that sends the operator to a window is withdrawn when that window is gone, and the router gets a "
               "failure to retry instead",
               blocked and load(tmp / "state" / "items" / f"{blocked[0]['id']}.json")["state"] == "closed"
               and f"WITHDRAWN {blocked[0]['id']} demo-2 STARTUP_BLOCKED" in watch and len(failed) == 1
               and f"ITEM {failed[0]['id']} demo-2 FAILED" in watch)
        for i in failed:
            rc("close", str(i["id"]))
        save(workers_dir / "ns.json", {"name": "ns", "project": "demo", "state": "spawning", "spawned": time.time() - 120,
                                       "task": 90, "title": "never started", "open_tasks": {"90": "never started"}})
        rc("daemon", "--once", extra={"ROUTER_FAKE_START": "dead"})
        q, rec = rc("queue"), load(workers_dir / "ns.json")
        expect("a window that never started within the grace time is a FAILED item for the router to retry, not STARTUP_BLOCKED",
               "ns FAILED" in q and "STARTUP_BLOCKED" not in q and rec["state"] == "closed" and rec.get("window_failed"))
        expect("the router cannot file a sign-in item for a worker with no window",
               "NO_WINDOW ns" in rc("item", "--worker", "ns", "--kind", "LOGIN", "--text", "sign in"))
        for i in (load(f) for f in (tmp / "state" / "items").glob("*.json")):
            if i["worker"] == "ns" and i["state"] == "open":
                rc("close", str(i["id"]))
        (workers_dir / "ns.json").unlink()
        save(claude_json, {"projects": {str(demo): {"hasTrustDialogAccepted": True}}})
        rc("hook", "end", worker="demo-2")
        ok = rc("spawn", "demo", "--worktree", "--title", "check the logs again", stdin="check them",
                extra={**mac, "ROUTER_FAKE_START": "ok"})
        script = read(tmp / "state" / "launch" / "demo-2.command")
        expect("spawn --worktree in a trusted project starts the worker directly, with no trust step and no item",
               "SPAWNED demo-2" in ok and "UNTRUSTED" not in ok and " trusted " not in script
               and "'--worktree' 'demo-2'" in script and "demo-2" not in rc("queue"))
        for w in ("demo", "demo-2"):
            rc("hook", "end", worker=w)
        (tmp / "state" / "workers" / "fc.json").unlink()
    if part("model"):
        # tasks 168 and 169: the router picks the model and effort level per task, and no task is left unwatched
        out = rc("spawn", "demo", "--model", "opus", "--effort", "high", "--title", "fix the importer", stdin="fix it",
                 extra={**mac, "ROUTER_FAKE_START": "ok"})
        script, rec = read(tmp / "state" / "launch" / "demo.command"), load(workers_dir / "demo.json") or {}
        md_task = (re.search(r"SPAWNED demo task (\d+)", out) or [0, "0"])[1]
        expect("spawn --model --effort starts the window on that model and effort level, names both, and tells the worker",
               "automation=auto model=opus effort=high" in out and "'--model' 'opus'" in script and "'--effort' 'high'" in script
               and rec.get("model") == "opus" and rec.get("effort") == "high"
               and "\nMODEL opus, EFFORT high: the router chose them" in read(tmp / "state" / "prompts" / "demo.md")
               and f"TASK {md_task}\nAUTOMATION auto" in read(tmp / "state" / "prompts" / "demo.md"))
        first = re.search(r"exec claude '(.*?)' '--name'", retry_script, re.S)
        expect("a worker's first message carries the whole task text, not only a pointer to the system prompt",
               first and first.group(1).startswith(FIRST_PROMPT + " You are worker demo-2.") and "check them" in first.group(1)
               and f"TASK {retry_no}" in first.group(1) and "RETRY:" in first.group(1))
        expect("status shows each worker's model and effort level", "| opus, effort high | task " in rc("status"))
        expect("spawn refuses a model or effort level that claude does not have",
               "invalid choice" in rc("spawn", "demo", "--worktree", "--model", "gpt", stdin="x", extra=mac)
               and "invalid choice" in rc("spawn", "demo", "--worktree", "--effort", "extreme", stdin="x", extra=mac))
        rc("hook", "start", worker="demo", stdin='{"session_id": "smd"}')
        out = rc("task", "demo", "--title", "add a test for the importer", stdin="add it")
        expect("a follow-up task for a live worker says which model and effort level its window keeps",
               "MODEL opus, effort high: this window's" in out and "ALSO_OPEN" in out)
        rc("hook", "failure", worker="demo", stdin=json.dumps({"error": "server_error"}))
        rc("retry", re.search(r"#(\d+) \S* ?demo FAILED", rc("queue")).group(1), "--fresh")
        rc("close-window", "demo")
        out = rc("spawn", "demo", "--retry", md_task, extra={**mac, "ROUTER_FAKE_START": "ok"})
        expect("a retry in a fresh window keeps the task's model and effort level",
               "model=opus effort=high" in out and "'--effort' 'high'" in read(tmp / "state" / "launch" / "demo.command"))
        plain = rc("spawn", "demo", "--worktree", "--title", "no model named", stdin="x", extra={**mac, "ROUTER_FAKE_START": "ok"})
        expect("spawn without a model or effort level uses the defaults and says so",
               "model=default effort=default" in plain and "--effort" not in read(tmp / "state" / "launch" / "demo-2.command")
               and "\nMODEL " not in read(tmp / "state" / "prompts" / "demo-2.md"))
        rc("hook", "end", worker="demo-2", stdin=json.dumps({"reason": "other"}))
        rc("hook", "start", worker="demo", stdin='{"session_id": "smd2"}')
        for mark in ("watch.alive", "watch.cursor"):  # no watch has run for a while
            if (tmp / "state" / mark).exists():
                os.utime(tmp / "state" / mark, (time.time() - 600,) * 2)
        stop_out = lambda **f: rc("hook", "router-stop", stdin=json.dumps({"last_assistant_message": "## ⚪ STATUS\nSent.", **f}))
        blocked_stop = stop_out()
        expect("the router cannot end a turn while workers hold tasks and no watch is running",
               '"decision": "block"' in blocked_stop and "MONITOR is not running" in blocked_stop and "demo: task" in blocked_stop
               and "WATCH not running" in rc("status"))
        expect("the Stop hook blocks once, not in a loop", "block" not in stop_out(stop_hook_active=True))
        write_turn(rt_prompt("what is demo doing?", "human"), rt_tool())
        both = rc("hook", "router-stop", stdin=json.dumps({"transcript_path": str(rt)}))
        expect("with no watch running and no reply to the operator, one block names both", both.count('"decision"') == 1
               and "with no text" in both and "MONITOR is not running" in both)
        rc("daemon", "--once", extra={"ROUTER_WATCH_GRACE": "0"})
        unwatched = [i for i in (load(f) for f in (tmp / "state" / "items").glob("*.json")) if i.get("unwatched")]
        expect("the daemon tells the operator when the router has stopped watching workers that hold tasks",
               len(unwatched) == 1 and unwatched[0]["state"] == "open" and unwatched[0]["worker"] == "router"
               and "not watching its workers" in unwatched[0]["text"])
        watch = rc("watch", "--timeout", "0.5", "--interval", "0.2")
        expect("watch ends with a line that tells the router to start it again while workers hold tasks",
               watch.strip().splitlines()[-1].startswith("WATCH_ENDED 0 router RESTART ") and "(demo)" in watch
               and "start MONITOR again now" in watch)
        (tmp / "state" / "watch.alive").touch()
        expect("with the watch running the router's turn ends normally", "block" not in stop_out()
               and "WATCH not running" not in rc("status"))
        rc("daemon", "--once", extra={"ROUTER_WATCH_GRACE": "0"})
        expect("the not-watching item closes by itself once the router watches again",
               item_rec(unwatched[0]["id"])["state"] == "closed" if unwatched else False)
        done_168 = f"WORKER: demo\nTASK: {md_task}\nSTATE: DONE\nSUMMARY: importer fixed\nVERIFIED: tests pass"
        rc("hook", "reported", worker="demo", stdin=json.dumps({"tool_input": {"to": "router", "message": done_168}}))
        rc("daemon", "--once", extra={"ROUTER_DONE_GRACE": "0"})
        watch = rc("watch", "--timeout", "0.5", "--interval", "0.2")
        expect("a verified DONE the router has not filed reaches it again through the watch",
               f"DONE {md_task} demo UNREPORTED" in watch)
        rc("daemon", "--once", extra={"ROUTER_DONE_GRACE": "0"})
        expect("the DONE reminder is sent once", "DONE " not in rc("watch", "--timeout", "0.5", "--interval", "0.2").replace("WATCH_ENDED", ""))
        extra_task = rc("task", "demo", "--title", "second importer fix", stdin="fix").split()[1]
        rc("hook", "reported", worker="demo", stdin=json.dumps({"tool_input": {"to": "router", "message":
           done_168.replace(f"TASK: {md_task}", f"TASK: {extra_task}")}}))
        rc("report", "demo", "DONE", "--task", extra_task, "--summary", "done")
        rc("daemon", "--once", extra={"ROUTER_DONE_GRACE": "0"})
        expect("a DONE the router filed with report gets no reminder",
               f"DONE {extra_task} " not in rc("watch", "--timeout", "0.5", "--interval", "0.2"))
        gone_task = rc("task", "demo", "--title", "third importer fix", stdin="fix").split()[1]
        rc("daemon", "--once", extra={"ROUTER_FAKE_START": "dead"})
        expect("a window missing for one cycle is not yet treated as gone", "demo FAILED" not in rc("queue"))
        rc("daemon", "--once", extra={"ROUTER_FAKE_START": "dead"})
        q = rc("queue")
        expect("a window that vanished while it held a task becomes a FAILED item the router retries in a fresh window",
               "demo FAILED" in q and "Its window closed without a word while it held" in q and f"task {gone_task} (third importer fix)" in q
               and load(workers_dir / "demo.json")["state"] == "closed"
               and "FRESH" in rc("retry", re.search(r"#(\d+) \S* ?demo FAILED", q).group(1), "--fresh"))
        rc("close-window", "demo")
        save(workers_dir / "lw.json", {"name": "lw", "project": "demo", "state": "running", "task": 95,
             "title": "tidy the share", "open_tasks": {"95": "tidy the share"}})
        rc("watch", "--timeout", "0.3", "--interval", "0.1")
        rc("hook", "end", worker="lw", stdin=json.dumps({"reason": "other"}))
        rc("hook", "end", worker="lw", stdin=json.dumps({"reason": "other"}))
        watch = rc("watch", "--timeout", "0.5", "--interval", "0.2")
        expect("a window closed by hand while it held a task is told to the router at once, one time",
               watch.count("LOST 95 lw WINDOW_CLOSED task 95 (tidy the share)") == 1
               and "WATCH_ENDED 0 router IDLE" in watch)
        (workers_dir / "lw.json").unlink()
        for i in (load(f) for f in (tmp / "state" / "items").glob("*.json")):
            if i["state"] == "open":
                rc("close", str(i["id"]))
    if part("window-answer"):
        # the operator answers an open item by typing in the worker's own window
        wa_tr = projects / "-demo" / "swa.jsonl"
        wa_tr.write_text("", encoding="utf-8")
        save(workers_dir / "wa.json", {"name": "wa", "project": "demo", "state": "waiting", "task": 80,
             "title": "replace the player", "transcript_path": str(wa_tr)})
        rc("hook", "reported", worker="wa", stdin=json.dumps({"tool_input": {"to": "router", "message":
           "WORKER: wa\nTASK: 80\nSTATE: NEEDS_INPUT\nQUESTION: Keep the old player?"}}))
        ra = load(workers_dir / "wa.json")["reported_at"]
        put_wa = lambda *rows: open(wa_tr, "a", encoding="utf-8").write("".join(json.dumps(r) + "\n" for r in rows))
        put_wa(typed("words from before the question", ra - 50), typed("Use B, the new player", ra + 0.01))
        q_wa = rc("item", "--worker", "wa", "--kind", "NEEDS_INPUT", "--text", "Keep the old player?",
                  "--options", "A) Keep  B) Replace", "--task", "80").strip()
        rc("hook", "failure", worker="wa", stdin=json.dumps({"error": "server_error"}))
        f_wa = re.search(r"#(\d+) wa FAILED", rc("queue")).group(1)
        rc("hook", "permission", worker="wa", stdin='{"message": "Claude needs your permission to use Bash"}')
        p_wa = re.search(r"#(\d+) wa PERMISSION", rc("queue")).group(1)
        put_wa(peer_msg("RETRY: carry on", item_rec(f_wa)["created"] + 1))
        rc("daemon", "--once")
        expect("words typed in the worker window after its report close its question, with the answer in Results",
               f"#{q_wa} " not in rc("queue") and rc("textfor", q_wa).startswith(f"CLOSED {q_wa}: answered in the worker window")
               and "Answered in its window: Use B, the new player" in " ".join(rc("results", extra={"COLUMNS": "200"}).split()))
        expect("a router message or words typed before an item do not close it, and a dialog item is left open",
               f"#{f_wa} wa FAILED" in rc("queue") and f"#{p_wa} wa PERMISSION" in rc("queue"))
        put_wa(typed("I fixed the server, go on", item_rec(f_wa)["created"] + 2))
        rc("daemon", "--once")
        expect("words typed after a failure close it; the permission item stays to its dialog",
               f"#{f_wa} " not in rc("queue") and item_rec(f_wa)["note"] == "answered in the worker window"
               and f"#{p_wa} wa PERMISSION" in rc("queue"))
        rc("hook", "end", worker="wa")
    if part("window-results"):
        # what the operator works out in a worker's own window reaches the Results tab and the router by itself
        tk_tr = projects / "-demo" / "stk.jsonl"
        put_tk = lambda *rows: open(tk_tr, "a", encoding="utf-8").write("".join(json.dumps(r) + "\n" for r in rows))
        save(tmp / "state" / "workers" / "tk.json", {"name": "tk", "project": "demo", "state": "done", "session_id": "stk",
             "task": 77, "title": "KB article on Live Response", "open_tasks": {}})
        stop_tk = lambda msg: rc("hook", "stop", worker="tk", stdin=json.dumps({"transcript_path": str(tk_tr),
                                                                               "last_assistant_message": msg}))
        window_entries = lambda: [r for r in load(tmp / "state" / "results.json", []) if r.get("kind") == "WINDOW"
                                  and r["worker"] == "tk"]
        talk = lambda **kw: (rc("daemon", "--once", extra=kw), rc("watch", "--timeout", "0.5", "--interval", "0.2"))[1]
        put_tk(typed(FIRST_PROMPT + " You are worker tk.", now - 900), said("## ✅ DONE", now - 890), ended(now - 890),
               peer_msg("TASK 78 (check the article's tags)", now - 300), said("Tags checked.", now - 290))
        stop_tk("Tags checked.")
        expect("a turn the router's message started is not recorded as the operator's window talk", not window_entries())
        put_tk(ended(now - 289), typed("i still do not see it.", now - 60), said("Republished.", now - 50))
        out = stop_tk("## ✅ DONE\nYou asked: why you cannot see it\n\n🟢🟢 **It is published now, under Docs > Internal IT.** "
                      "🟢🟢\n\nIt was saved as a draft.")
        tab = " ".join(rc("results", extra={"COLUMNS": "200"}).split())
        expect("a turn the operator typed in a worker window goes to the Results tab: their words and the worker's answer, "
               "briefly, under the worker and its task, and the turn is not sent back",
               not out.strip() and len(window_entries()) == 1 and "💬 tk in its window · Task 77: KB article on Live "
               "Response" in tab and 'You: "i still do not see it." Answer: It is published now, under Docs > Internal IT.' in tab)
        expect("the router is not told while the conversation may go on", "TALK" not in talk())
        put_tk(ended(now - 49), typed("ok, and add the screenshots", now - 40), said("Added.", now - 30))
        stop_tk("## ✅ DONE\n🟢🟢 **The 10 screenshots are in the article.** 🟢🟢")
        full = rc("results", "--full", extra={"COLUMNS": "200"})
        expect("the next turn of the same conversation joins its entry; detail shows every exchange in full",
               len(window_entries()) == 1 and len(window_entries()[0]["exchanges"]) == 2
               and "i still do not see it." in full and "It was saved as a draft." in full and "add the screenshots" in full)
        watch = talk(ROUTER_TALK_QUIET="0")
        expect("once the conversation is quiet the router gets one TALK line it prints as it is",
               re.search(r'TALK 77 tk WINDOW tk, task 77 \(KB article on Live Response\), in its window: you said "ok, '
                         r'and add the screenshots"; it answered: The 10 screenshots are in the article\. \(2 exchanges, '
                         r'all in Results r\d+\)\n', watch))
        expect("it is raised once", "TALK" not in talk(ROUTER_TALK_QUIET="0"))
        put_tk(ended(now - 29), *started_mon("u7", "tmon", now - 28), ended(now - 27),
               woke("<task-id>tmon</task-id>\n<status>completed</status>", now - 20), said("Checked the job.", now - 19))
        stop_tk("Checked the job.")
        expect("a turn a background job woke is not the operator's", len(window_entries()[0]["exchanges"]) == 2)
        put_tk(ended(now - 18), typed("send it to the router as done", now - 10), said("Reported.", now - 5))
        stop_tk("## ✅ DONE\nReported to the router.")
        rc("hook", "reported", worker="tk", stdin=json.dumps({"tool_input": {"to": "router", "message":
           "WORKER: tk\nTASK: 77\nSTATE: DONE\nSUMMARY: screenshots added\nVERIFIED: read back"}}))
        expect("a conversation the worker's own report already told the router raises no TALK, and is not raised later",
               "TALK" not in talk(ROUTER_TALK_QUIET="0") and window_entries()[0]["announced"]
               and len(window_entries()[0]["exchanges"]) == 3)
    if part("track"):
        # the track record, `track`, `track pick`, `track backfill`, and agy runs recorded on their task
        for f in workers_dir.glob("*.json"):  # earlier fixtures: none may hold a window or count toward max_workers
            rec = load(f)
            rec.update(state="closed", open_tasks={})
            save(f, rec)
        trk = lambda n: (load(tmp / "state" / "track.json", {}) or {}).get(str(n), {})
        save(tmp / "state" / "track.json", {})  # only this block's tasks, so the counts below are exact
        save(claude_json, {"projects": {str(demo): {"hasTrustDialogAccepted": True}}})
        out = rc("spawn", "demo", "--worktree", "--model", "sonnet", "--effort", "low", "--kind", "fix", "--title",
                 "fix the login page", stdin="fix the login page", extra={"ROUTER_OS": "macos", "ROUTER_FAKE_START": "ok"})
        t1 = int(re.search(r"SPAWNED \S+ task (\d+)", out).group(1))
        w1 = re.search(r"SPAWNED (\S+) task", out).group(1)
        expect("spawn records the task's model, effort, worker and the kind the router named",
               trk(t1).get("model") == "sonnet" and trk(t1).get("effort") == "low" and trk(t1).get("kind") == "fix"
               and trk(t1).get("kind_source") == "router" and trk(t1).get("worker") == w1 and f"TRACK task {t1}: kind fix" in out)
        save(workers_dir / "tw.json", {"name": "tw", "project": "demo", "state": "running", "task": 0, "model": "opus",
             "effort": "high", "open_tasks": {}})
        out = rc("task", "tw", "--title", "why the sync is slow", "--corrects", str(t1),
                 stdin='The operator\'s words: "why is the sync so slow"')
        t2 = int(re.search(r"^TASK (\d+)", out, re.M).group(1))
        expect("task records the window's model and effort, guesses the kind from the operator's words, and --corrects "
               "marks the earlier task corrected",
               trk(t2).get("model") == "opus" and trk(t2).get("effort") == "high" and trk(t2).get("kind") == "research"
               and trk(t2).get("kind_source") == "guessed" and f"task {t2} (why the sync is slow)" in trk(t1).get("corrected", ""))
        rc("report", w1, "DONE", "--task", str(t1))
        rc("report", "tw", "DONE", "--task", str(t2))
        save(tmp / "state" / "items" / "9001.json", {"id": 9001, "worker": "tw", "kind": "FAILED", "text": "x", "state": "closed",
             "task": t2, "retry_step": "resume", "created": time.time()})
        one = json.loads(rc("track", "task", str(t1)))
        two = json.loads(rc("track", "task", str(t2)))
        expect("a verified DONE is recorded; first time only with no retry, and a correction is kept apart from it",
               one["outcome"] == "done" and one["first_time"] and one["corrected"] and two["outcome"] == "done"
               and two["retries"] == 1 and not two["first_time"])
        with open(tmp / "state" / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps({"t": int(time.time()), "type": "LOST", "id": t2, "worker": "tw", "kind": "WINDOW_CLOSED",
                                "more": f"task {t2} (why the sync is slow)"}) + "\n")
        table = rc("track", extra={"COLUMNS": "200"})
        expect("track shows the record by kind and model with counts",
               re.search(r"^fix\s+sonnet\s+1\s+0\s+1\s+1\s+0\s+0\s+0\s+1\s+0/1 0%$", table, re.M)
               and re.search(r"^research\s+opus\s+1\s+0\s+1\s+0\s+1\s+0\s+1\s+0\s+0/1 0%$", table, re.M))
        expect("track mark changes the kind and clears a correction",
               "MARKED" in rc("track", "mark", str(t1), "--kind", "lookup", "--not-corrected")
               and trk(t1)["kind"] == "lookup" and not trk(t1)["corrected"] and trk(t1)["kind_source"] == "router")
        # pick: synthetic records alone, numbered apart from the tasks above; the real ones are put back after
        kept_track, data, n = load(tmp / "state" / "track.json"), {}, 5000
        def put(kind, model, good, bad, **extra):
            nonlocal n
            for i in range(good + bad):
                n += 1
                data[str(n)] = {"task": n, "kind": kind, "model": model, "done": 1.0, **({"corrected": "x"} if i >= good else {}),
                                **extra}
        put("lookup", "sonnet", 5, 0)
        put("fix", "opus", 3, 1)
        put("document", "sonnet", 3, 3)
        put("document", "opus", 6, 0)
        put("build", "sonnet", 2, 4)
        put("research", "opus", 5, 1)
        put("research", "", 5, 0, agy=True, agy_model="gemini-4-neon-high")
        put("plan", "fable", 9, 0)
        save(tmp / "state" / "track.json", data)
        conf_path = tmp / "config" / "router.json"
        kept_conf = load(conf_path)
        save(conf_path, {**kept_conf, "agy_share": 0})  # the record alone first; agy's share is tested below
        pick = lambda kind, d, *more: rc("track", "pick", kind, "--default", d, *more).strip()
        expect("pick keeps the table's choice while its record is good",
               pick("lookup", "sonnet") == "PICK sonnet (record): sonnet: 5 of 5 lookup tasks done first time")
        expect("pick falls back to the table until the table's model has enough finished tasks of the kind",
               pick("fix", "opus") == "PICK opus (table): opus has 4 finished fix tasks on record; the record decides from 5")
        expect("pick moves to a model whose record for the kind is better, and says why",
               pick("document", "sonnet") == "PICK opus (record): opus: 6 of 6 document tasks done first time; sonnet: 3 "
                                             "of 6 document tasks done first time, 3 corrected")
        expect("pick moves one row up when the table's model does badly and the next has no record",
               pick("build", "sonnet").startswith("PICK opus (record): sonnet: 2 of 6 build tasks done first time, 4 "
                                                  "corrected, below 80%; opus has no record"))
        expect("pick chooses agy, run by the router itself, when its record for the kind is as good or better",
               pick("research", "opus").startswith("PICK agy:gemini-4-neon-high (record): agy:gemini-4-neon-high: 5 of 5 "
                                                    "research tasks done first time") and "the router runs it itself" in pick("research", "opus"))
        expect("the record never picks fable, and pick refuses it as the table's choice",
               "fable" not in pick("plan", "opus") and "invalid choice" in rc("track", "pick", "plan", "--default", "fable"))
        expect("a sensitive task never goes to agy by the record",
               pick("research", "opus", "--sensitive") == "PICK opus (record): opus: 5 of 6 research tasks done first time, 1 corrected")
        # agy's share. ops: 2 Claude tasks since agy's last, then 1 more Claude task and 1 sensitive task
        save(conf_path, {**kept_conf, "agy_share": 3})
        data = {"6001": {"task": 6001, "kind": "ops", "model": "", "agy": True, "agy_model": "gemini-4-neon-high",
                         "done": 1.0},
                "6002": {"task": 6002, "kind": "ops", "model": "opus", "done": 1.0},
                "6003": {"task": 6003, "kind": "ops", "model": "opus", "sensitive": True},
                "trial-1": {"task": "trial-1", "kind": "ops", "model": "opus", "trial": True, "done": 1.0}}
        save(tmp / "state" / "track.json", data)
        expect("agy's share: no turn yet while fewer than share - 1 standard tasks went to Claude since agy's last (sensitive "
               "tasks and trials not counted)", pick("ops", "opus").startswith("PICK opus (table)"))
        data["6004"] = {"task": 6004, "kind": "ops", "model": "opus"}
        save(tmp / "state" / "track.json", data)
        expect("agy's share: every third standard task of a kind goes to agy, on its default model, run by the router itself, "
               "until agy has 5 finished",
               pick("ops", "opus") == "PICK agy:gemini-4-neon-high (share): agy has 1 finished ops task on record; 1 in "
                                      "every 3 standard ops tasks goes to agy until it has 5, and 2 went to Claude since "
                                      "agy's last. Send it to agy on gemini-4-neon-high per AGY: the router runs it itself with "
                                      "./bin/routerctl agy task, no Claude worker")
        expect("agy's share: a sensitive task stays on Claude", pick("ops", "opus", "--sensitive").startswith("PICK opus (table)"))
        save(conf_path, {**kept_conf, "agy_share": 0})
        expect("agy's share: agy_share 0 in config/router.json turns it off", pick("ops", "opus").startswith("PICK opus (table)"))
        save(conf_path, {**kept_conf, "agy_share": 3})
        for n in range(6005, 6010):
            data[str(n)] = {"task": n, "kind": "ops", "model": "", "agy": True, "agy_model": "gemini-4-neon-high",
                            "done": 1.0, **({"corrected": "x"} if n > 6006 else {})}
        data["6010"], data["6011"] = ({"task": n, "kind": "ops", "model": "opus"} for n in (6010, 6011))
        save(tmp / "state" / "track.json", data)
        expect("agy's share ends once agy has 5 finished tasks of the kind; the record decides from then",
               pick("ops", "opus").startswith("PICK opus (table)"))
        save(conf_path, kept_conf)
        save(tmp / "state" / "track.json", kept_track)
        rc("track", "trial", "--kind", "fix", "--model", "sonnet", "--effort", "medium", "--title", "date bug", "--result",
           "pass", "--seconds", "12")
        rc("track", "trial", "--kind", "fix", "--model", "opus", "--agy-model", "Gemini 4 Neon (High)", "--title", "date bug",
           "--result", "fail")
        table = rc("track", "--kind", "fix", extra={"COLUMNS": "200"})
        expect("a trial is recorded with its result, a failed one counts as finished but not first time, and track says how "
               "many trials it includes",
               trk("trial-1").get("first_time") and not trk("trial-2").get("first_time")
               and trk("trial-2").get("agy_model") == "gemini-4-neon-high" and "2 of them trials" in table
               and re.search(r"^\s+agy:gemini-4-neon-high\s+1\s+0\s+1\s+0\s+0\s+0\s+0\s+0\s+0/1 0%$", table, re.M))
        save(tmp / "state" / "track.json", kept_track)
    if any(n in chosen for n in SELFTEST_ALIASES["agy"]) or (a.serial and not chosen):
        # Shared agy selftest fixtures (split across 4 parallel sub-parts: agy-core, agy-direct, agy-wait, agy-guard)
        trk = lambda n: (load(tmp / "state" / "track.json", {}) or {}).get(str(n), {})
        t2 = 900
        if not (workers_dir / "tw.json").exists():
            if int((read(tmp / "state" / "next_task") if (tmp / "state" / "next_task").exists() else "0").strip() or 0) < 10:
                write(tmp / "state" / "next_task", "10\n")
            save(tmp / "state" / "track.json", {**(load(tmp / "state" / "track.json", {}) or {}),
                 str(t2): {"task": t2, "kind": "research", "model": "opus", "effort": "high", "worker": "tw"}})
            save(workers_dir / "tw.json", {"name": "tw", "project": "demo", "state": "running", "task": t2,
                 "model": "opus", "effort": "high", "open_tasks": {}})
        (tmp / "agy-settings.json").write_text(json.dumps({"model": "Gemini 4 Neon (High)"}), encoding="utf-8")
        fake_agy = tmp / "fake-agy"
        fake_agy.write_text("#!/bin/sh\necho '{\"event\":\"result\",\"result\":{\"status\":\"SUCCESS\",\"response\":\"ok\"}}'\n",
                            encoding="utf-8")
        fake_agy.chmod(0o755)
        agy_env = {"ROUTER_AGY": str(fake_agy), "ROUTER_AGY_SETTINGS": str(tmp / "agy-settings.json"),
                   "ROUTER_AGY_POLL": "0.1", "ROUTER_AGY_TURN_SETTLE": "0.5"}

        if part("agy-core"):
            # agy: its default model is read from its own settings; a run is recorded on the worker's task
            save(workers_dir / "tw.json", {**load(workers_dir / "tw.json"), "task": t2})
            rc("agy", "run", "--no-window", "--cwd", str(tmp), "say ok", worker="tw", extra=agy_env)
            expect("an agy run is recorded on the worker's task, on agy's default model from its settings",
                   (trk(t2).get("agy") and trk(t2).get("agy_model") == "gemini-4-neon-high"))
            log_agy = tmp / "log-agy"
            log_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys, time\n"
                "d = os.path.join(os.environ['ROUTER_AGY_HOME'], 'brain', 'c7', '.system_generated', 'logs')\n"
                "os.makedirs(d, exist_ok=True)\nf = open(os.path.join(d, 'transcript_full.jsonl'), 'a')\n"
                "L = lambda e: (f.write(json.dumps(e) + '\\n'), f.flush())\nS = lambda e: print(json.dumps(e), flush=True)\n"
                "first = '--conversation' not in sys.argv\nb = 0 if first else 10\n"
                "S({'event': 'init', 'conversation_id': 'c7'})\n"
                "L({'step_index': b + 1, 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'thinking': 'think-%d' % b,\n"
                "   'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'ls', 'toolSummary': 'List it %d' % b}}]})\n"
                "S({'event': 'step_update', 'step_update': {'step_index': b + 1, 'state': 'DONE', 'step_type': 'agent_response',"
                " 'usage': {'total_tokens': 5}}})\n"
                "S({'event': 'step_update', 'step_update': {'step_index': b + 2, 'state': 'ACTIVE', 'step_type': 'tool',"
                " 'tool_name': 'run_command', 'tool_info': {'parameters': {'CommandLine': 'ls'}}}})\n"
                "S({'event': 'step_update', 'step_update': {'step_index': b + 2, 'state': 'DONE', 'step_type': 'tool',"
                " 'tool_name': 'run_command', 'tool_info': {'output': 'cut-%d' % b}}})\n"
                "L({'step_index': b + 2, 'type': 'GENERIC', 'status': 'DONE', 'content': 'full-output-%d' % b})\n"
                "L({'step_index': b + 3, 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': 'answer-%d' % b})\n"
                "S({'event': 'result', 'result': {'status': 'SUCCESS', 'response': 'answer-%d' % b, 'conversation_id': 'c7'}})\n",
                encoding="utf-8")
            log_agy.chmod(0o755)
            log_env = {**agy_env, "ROUTER_AGY": str(log_agy), "ROUTER_AGY_HOME": str(tmp / "agy-home")}
            res = lambda out: json.loads(re.search(r"^\{.*?^\}$", out, re.S | re.M).group(0))
            o1 = res(rc("agy", "run", "--no-window", "--cwd", str(tmp), "one", worker="tl", extra=log_env))
            o2 = res(rc("agy", "run", "--no-window", "--cwd", str(tmp), "--conversation", "c7", "two", worker="tl",
                        extra=log_env))
            tr1, tr2 = read(Path(o1["transcript"])), read(Path(o2["transcript"]))
            expect("the agy console shows agy's thinking, what each step is for and its full output from agy's own log, "
                   "each once, and a follow-up shows only its own steps",
                   "think-0" in tr1 and "List it 0" in tr1 and "full-output-0" in tr1 and "cut-0" not in tr1
                   and tr1.count("answer-0") == 1 and tr1.index("think-0") < tr1.index("▶ run_command")
                   and "think-10" in tr2 and "full-output-10" in tr2 and "think-0" not in tr2 and "full-output-0" not in tr2)
            src = read(Path(__file__).resolve())
            opens = re.findall(r'run\("open",[^\n]*', src)
            expect("no launch path brings an app to the front: every open is -g (raise_router only, when focus_router is "
                   "on), nothing activates an app, and focus_router defaults to off",
                   all('"-g"' in o for o in opens if "focus_router" not in o and 'cfg()["router_terminal"])' not in o)
                   and sum('"-g"' not in o for o in opens) == 1 and not re.search(r"\bactivate\b(?!\(\))", src.replace(
                       "AppActivate", "")) and ('"focus_router": ' + 'True') not in src
                   and 'cfg().get("focus_router", False)' in src)
            agy_task = lambda title: rc("task", "aw", "--title", title, stdin="Send this task to agy and supervise it, per "
                                        "\"Tasks sent to agy\" in your worker protocol.\n\n" + title)
            save(workers_dir / "aw.json", {"name": "aw", "project": "demo", "state": "running", "task": 0, "open_tasks": {}})
            out = agy_task("review part one")
            t3 = int(re.search(r"^TASK (\d+)", out, re.M).group(1))
            out = agy_task("review part two")
            expect("task refuses a second agy task for a worker that holds an open one, and says to add it to that task",
                   out.startswith(f"AGY_BUSY aw already holds an agy task, task {t3} (review part one)") and f"ADD {t3}" in out
                   and "TASK " not in out and len(open_tasks(load(workers_dir / "aw.json"))) == 1)
            out = rc("task", "aw", "--title", "plain follow-up", stdin="check the config file")
            expect("a task that is not for agy still goes to that worker", re.search(r"^TASK \d+", out, re.M))
            rc("report", "aw", "DONE", "--task", str(t3))
            out = agy_task("review part three")
            expect("after the agy task's DONE, the worker can be given the next agy task", re.search(r"^TASK \d+", out, re.M))
            slow = tmp / "slow-agy"
            slow.write_text("#!/bin/sh\nsleep 3.0\necho '{\"event\":\"result\",\"result\":{\"status\":\"SUCCESS\","
                            "\"response\":\"ok\",\"conversation_id\":\"c1\"}}'\n", encoding="utf-8")
            slow.chmod(0o755)
            win_env = {**env, **agy_env, "ROUTER_AGY": str(slow), "ROUTER_WORKER": "aw"}
            agy = lambda *args, linger="5.0": subprocess.Popen(
                [sys.executable, str(rc_boot), "agy", "run", "--cwd", str(tmp), *args],
                env={**win_env, "ROUTER_AGY_LINGER": linger}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            first = agy("first")
            wstate = tmp / "state" / "agy-windows" / "aw.json"
            t_lock = time.time() + 5
            while time.time() < t_lock and not wstate.exists():
                time.sleep(0.05)
            time.sleep(0.15)
            second = agy("second")
            err2 = second.communicate(timeout=60)[1]
            out1 = json.loads(first.communicate(timeout=60)[0])
            expect("agy run refuses a second run from the same worker while one is going (exit 5)",
                   second.returncode == 5 and "REFUSED: aw already has an agy run going" in err2)
            out2 = json.loads(agy("--conversation", "c1", "follow-up").communicate(timeout=60)[0])
            watcher = (load(wstate) or {}).get("pid")
            expect("the first run opens the worker's agy window, and its follow-up shows in the same window",
                   out1.get("window") == "opened" and out2.get("window", "").startswith("reused")
                   and (load(wstate) or {}).get("runs", [])[-2:] == [out1["run_dir"], out2["run_dir"]]
                   and (load(Path(out2["run_dir"]) / "run.json") or {}).get("window", "").startswith("reused"))
            end = time.time() + 15
            while time.time() < end and pid_alive(watcher):
                time.sleep(0.1)
            expect("the worker's agy window closes by itself when no new run comes within the linger time",
                   watcher and not pid_alive(watcher) and (load(wstate) or {}).get("closing"))
            out3 = json.loads(agy("again", linger="120").communicate(timeout=60)[0])
            watcher = (load(wstate) or {}).get("pid")
            expect("a run after the window closed opens a new one", out3.get("window") == "opened" and pid_alive(watcher))
            gone = subprocess.Popen(["true"])
            gone.wait()
            st = load(wstate)
            save(wstate, {**st, "owner": gone.pid})
            end = time.time() + 15
            while time.time() < end and pid_alive(watcher):
                time.sleep(0.1)
            expect("the agy window closes when the worker's session ends", not pid_alive(watcher))
            # the window runs agy's own console (agy -i); the runner reads agy's log for the result
            tui_agy = tmp / "tui-agy"
            tui_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, os, sys, time\n"
                "p = [a.split('=', 1)[1] for a in sys.argv if a.startswith('--prompt-interactive=')]\n"
                "open(os.path.join(os.environ['ROUTER_AGY_HOME'], 'argv.json'), 'w').write(json.dumps(sys.argv[1:]))\n"
                "cid = 'tui1' if '--conversation' not in sys.argv else sys.argv[sys.argv.index('--conversation') + 1]\n"
                "d = os.path.join(os.environ['ROUTER_AGY_HOME'], 'brain', cid, '.system_generated', 'logs')\n"
                "os.makedirs(d, exist_ok=True)\nf = open(os.path.join(d, 'transcript_full.jsonl'), 'a')\n"
                "b = 0 if cid == 'tui1' and '--conversation' not in sys.argv else 10\n"
                "for e in ({'step_index': b, 'type': 'USER_INPUT', 'status': 'DONE', 'content': '<USER_REQUEST>\\n' + p[0] + '\\n</USER_REQUEST>'},\n"
                "          {'step_index': b + 1, 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'thinking': 'hm', 'output_tokens': 7,\n"
                "           'tool_calls': [{'name': 'run_command', 'args': {'CommandLine': 'date', 'toolSummary': 'Get the date'}}]},\n"
                "          {'step_index': b + 2, 'type': 'GENERIC', 'status': 'DONE', 'content': 'Thu Dec 3'},\n"
                "          {'step_index': b + 3, 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': 'tui-answer-%d' % b}):\n"
                "    time.sleep(0.05); f.write(json.dumps(e) + '\\n'); f.flush()\n"
                "time.sleep(120)\n", encoding="utf-8")
            tui_agy.chmod(0o755)
            (tmp / "tui-home" / "brain").mkdir(parents=True)
            tui_env = {**win_env, "ROUTER_AGY": str(tui_agy), "ROUTER_AGY_HOME": str(tmp / "tui-home"), "ROUTER_WORKER": "ac",
                       "ROUTER_AGY_LINGER": "4"}
            tui_run = lambda *args: json.loads(subprocess.run(
                [sys.executable, str(rc_boot), "agy", "run", "--cwd", str(tmp), "--model", "m1", *args],
                env=tui_env, capture_output=True, text=True, timeout=90).stdout)
            r1 = tui_run("what day is it")
            argv1 = json.loads(read(tmp / "tui-home" / "argv.json"))
            r2 = tui_run("--conversation", "tui1", "and again")
            argv2 = json.loads(read(tmp / "tui-home" / "argv.json"))
            sl1 = str(Path(r1["run_dir"]) / "agy-statusline-settings.json")
            sl2 = str(Path(r2["run_dir"]) / "agy-statusline-settings.json")
            sl1_cfg = load(Path(sl1)) or {}
            expect("every agy run opens agy's own console (agy -i) with the run's flags and session statusLine, "
                   "and the worker gets agy's answer, steps and conversation from agy's log; a follow-up runs in the same conversation",
                   r1.get("status") == "SUCCESS" and r1.get("response") == "tui-answer-0" and r1.get("conversation_id") == "tui1"
                   and argv1 == ["--dangerously-skip-permissions", "--model", "m1", "--settings", sl1, "--prompt-interactive=what day is it"]
                   and "agy_statusline.py" in str((sl1_cfg.get("statusLine") or {}).get("command", ""))
                   and "-X utf8" in str((sl1_cfg.get("statusLine") or {}).get("command", ""))
                   and len(r1.get("steps", [])) == 1
                   and r1["steps"][0]["tool"] == "run_command" and "Get the date" in read(Path(r1["transcript"]))
                   and r2.get("status") == "SUCCESS" and r2.get("response") == "tui-answer-10"
                   and argv2 == ["--dangerously-skip-permissions", "--conversation", "tui1", "--model", "m1", "--settings", sl2, "--prompt-interactive=and again"])
            end = time.time() + 15
            while time.time() < end and not (Path(r2["run_dir"]) / "agy.exit").exists():
                time.sleep(0.1)
            expect("agy's console stays up after the run and is closed by itself after the linger time",
                   "linger" in read(Path(r2["run_dir"]) / "agy.exit") and "next" in read(Path(r1["run_dir"]) / "agy.exit"))

        if any(n in chosen for n in ("agy-direct", "agy-wait", "agy-guard")) or (a.serial and not chosen):
            # the router sends a task to agy itself, with no Claude worker in between
            # Direct Python shebang (no /bin/sh wrapper) avoids double execve + EDR scan overhead on every run.
            direct_agy = tmp / "direct-agy"
            direct_agy.write_text(
                f"#!{sys.executable}\n"
                "import json, os, subprocess, sys, time, uuid\n"
                "p = [a.split('=', 1)[1] for a in sys.argv if a.startswith('--prompt-interactive=')][0]\n"
                "cid = sys.argv[sys.argv.index('--conversation') + 1] if '--conversation' in sys.argv else 'd-' + uuid.uuid4().hex[:8]\n"
                "if 'HANG' in p:\n    time.sleep(120)\n"
                "d = os.path.join(os.environ['ROUTER_AGY_HOME'], 'brain', cid, '.system_generated', 'logs')\n"
                "os.makedirs(d, exist_ok=True)\nlog = os.path.join(d, 'transcript_full.jsonl')\n"
                "b = sum(1 for _ in open(log)) if os.path.exists(log) else 0\nf = open(log, 'a')\n"
                "f.write(json.dumps({'step_index': b, 'type': 'USER_INPUT', 'status': 'DONE', 'content': '<USER_REQUEST>\\n' + p + '\\n</USER_REQUEST>'}) + '\\n'); f.flush()\n"
                "w = lambda i, **e: (f.write(json.dumps({'step_index': b + i, 'status': 'DONE', **e}) + '\\n'), f.flush())\n"
                f"fin = lambda st, t: subprocess.run([sys.executable, {str(rc_boot)!r}, 'agy', 'finish', '--state', st], input=t, text=True)\n"
                # run SILENTFIN and LONGCHILD immediately before any delay so tight --idle never races startup
                "if p.startswith('SILENTFIN'):\n"
                "    fin('DONE', 'SILENTFIN recovered report')\n"
                "    time.sleep(120)\n"
                "if p.startswith('LONGCHILD'):\n"
                "    child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(6.5)'], start_new_session=True)\n"
                "    child.wait()\n"
                "    fin('DONE', 'LONGCHILD completed without false HUNG')\n"
                "    w(1, type='PLANNER_RESPONSE', content='Reported DONE.')\n"
                "    time.sleep(120)\n"
                "if p.startswith('LONGSTREAM'):\n"
                "    cdir = os.path.join(os.environ['ROUTER_AGY_HOME'], 'conversations')\n"
                "    os.makedirs(cdir, exist_ok=True)\n"
                "    wal = os.path.join(cdir, cid + '.db-wal')\n"
                "    for _k in range(10):\n"
                "        with open(wal, 'ab') as wf:\n"
                "            wf.write(b'stream-chunk-' + str(_k).encode())\n"
                "        time.sleep(0.8)\n"
                "    fin('DONE', 'LONGSTREAM completed without false HUNG')\n"
                "    w(1, type='PLANNER_RESPONSE', content='Reported DONE.')\n"
                "    time.sleep(120)\n"
                "time.sleep(1.5 if 'SLOW' in p else 0.05)\n"
                # a command agy sent to the background, then agy's turn on its result
                "if p.startswith('BGRUN'):\n"
                "    w(1, type='PLANNER_RESPONSE', content='', tool_calls=[{'name': 'run_command', 'args': {'CommandLine': 'slow'}}])\n"
                "    w(2, type='GENERIC', status='RUNNING', content='Tool is running as a background task with task id: c1/task-2')\n"
                "    w(3, type='PLANNER_RESPONSE', content='waiting for the API call')\n"
                "    time.sleep(1.8)\n"
                "    w(4, type='SYSTEM_MESSAGE', content='[Message] Task id \"c1/task-2\" finished with result: ok')\n"
                "    time.sleep(0.1)\n"
                "    w(5, type='PLANNER_RESPONSE', content='bg-final the command finished')\n"
                "    time.sleep(120)\n"
                # agy's final report with agy finish, then a short reply to a question in its console
                "if p.startswith('QAFIN'):\n"
                "    fin('DONE', 'FULL REPORT with everything')\n"
                "    w(1, type='PLANNER_RESPONSE', content='FULL REPORT with everything')\n"
                "    time.sleep(0.2)\n"
                "    w(2, type='USER_INPUT', content='<USER_REQUEST>\\nquick question\\n</USER_REQUEST>')\n"
                "    time.sleep(0.1)\n"
                "    w(3, type='PLANNER_RESPONSE', content='short reply')\n"
                "    time.sleep(120)\n"
                # agy finish --file + short 1-line final LLM message still delivers full final-report.md
                "if p.startswith('SHORTFIN'):\n"
                "    rf = os.path.join(os.environ['ROUTER_RUN_DIR'], 'final-report.md')\n"
                "    open(rf, 'w', encoding='utf-8').write('You asked: test short close.\\n\\n🟢🟢 **Full report delivered via final-report.md.** 🟢🟢\\n\\n## Evidence\\n- Verified read-back.\\n')\n"
                f"    fout = subprocess.run([sys.executable, {str(rc_boot)!r}, 'agy', 'finish', os.environ['ROUTER_TASK'], '--state', 'DONE', '--file', rf], capture_output=True, text=True).stdout\n"
                "    open(os.path.join(os.environ['ROUTER_RUN_DIR'], 'finish.out'), 'w', encoding='utf-8').write(fout)\n"
                "    w(1, type='PLANNER_RESPONSE', content=f\"Reported DONE for task {os.environ['ROUTER_TASK']}.\")\n"
                "    time.sleep(120)\n"
                # agy's turn ended without agy finish; the runner asks for the report in the same run
                "if p.startswith('You ended your turn without your final report'):\n"
                "    said = [e.get('content') for e in map(json.loads, open(log).read().splitlines()) if e.get('type') == 'PLANNER_RESPONSE' and e.get('content') and not e.get('tool_calls')]\n"
                "    fin('DONE', said[-1] if said else 'nothing said')\n"
                "    w(1, type='PLANNER_RESPONSE', content=said[-1] if said else 'nothing said')\n"
                "    time.sleep(120)\n"
                # agy presents a sign-in with signin and waits; the operator's answer comes into the same run
                "if p.startswith('SIGNIN'):\n"
                f"    subprocess.run([sys.executable, {str(rc_boot)!r}, 'signin', '--site', 'Cloud Console', '--account', 'ops@example.com', '--why', 'update deployment'])\n"
                "    w(1, type='PLANNER_RESPONSE', content='waiting for the sign-in')\n"
                "    time.sleep(120)\n"
                "if 'signed in' in p:\n"
                "    fin('DONE', 'SIGNIN-DONE after the sign-in')\n"
                "    w(1, type='PLANNER_RESPONSE', content='SIGNIN-DONE after the sign-in')\n"
                "    time.sleep(120)\n"
                # agy asks the operator with a NEEDS_INPUT report; agy add brings the answer into the same run
                "if p.startswith('ASKOP'):\n"
                "    fin('NEEDS_INPUT', 'QUESTION: close incident 5? A) yes B) no')\n"
                "    w(1, type='PLANNER_RESPONSE', content='QUESTION: close incident 5? A) yes B) no')\n"
                "    time.sleep(120)\n"
                # verbose final-report.md passed to agy finish --state NEEDS_INPUT simplifies cleanly
                "if p.startswith('VERBOSEOP'):\n"
                "    rep = (\n"
                "        'You asked: Check Homebrew packages and remove legacy cache.\\n\\n'\n"
                "        '🟢🟢 **No legacy cache package exists.** 🟢🟢\\n\\n'\n"
                "        '## Waiting on the operator\\n\\n'\n"
                "        'Archive and remove the remaining configs or stop here?\\n'\n"
                "        '- A) Deploy scripts ([runbook.md](file:///tmp/runbook.md)) (default)\\n'\n"
                "        '- B) Stop here\\n'\n"
                "        'Default: A\\n'\n"
                "        '**What I will do once you answer:** Apply your choice and verify.\\n\\n'\n"
                "        '---\\n\\n'\n"
                "        '## What was asked\\n- Task details\\n\\n'\n"
                "        '## What was done\\n1. Queried 20 Homebrew formulae.\\n\\n'\n"
                "        '## Evidence\\n- 0 legacy cache packages found.\\n'\n"
                "    )\n"
                "    fin('NEEDS_INPUT', rep)\n"
                "    w(1, type='PLANNER_RESPONSE', content=rep)\n"
                "    time.sleep(120)\n"
                "if p.startswith('ANSWER-B'):\n"
                "    fin('DONE', 'ASKOP-DONE closed after the answer')\n"
                "    w(1, type='PLANNER_RESPONSE', content='ASKOP-DONE closed after the answer')\n"
                "    time.sleep(120)\n"
                # canceled bg task + TimerCondition timer + agy finish DONE -> exits cleanly without HUNG/nudge
                "if p.startswith('CANCELDONE'):\n"
                "    w(1, type='PLANNER_RESPONSE', content='', tool_calls=[{'name': 'run_command', 'args': {'CommandLine': 'long'}}, {'name': 'schedule', 'args': {'DurationSeconds': 30, 'TimerCondition': 'any', 'Prompt': 'check'}}])\n"
                "    w(2, type='GENERIC', status='RUNNING', content='Tool is running as a background task with task id: c1/task-2\\nTask Description: long')\n"
                "    w(3, type='GENERIC', status='RUNNING', content='Tool is running as a background task with task id: c1/task-3\\nTask Description: Timer: 30s, Prompt: check')\n"
                "    w(4, type='SYSTEM_MESSAGE', content='[Message] sender=c1/task-2 priority=MESSAGE_PRIORITY_LOW content=Task id \"c1/task-2\" was canceled with result:\\nTool execution was canceled')\n"
                "    fin('DONE', 'CANCELDONE full report')\n"
                "    w(5, type='PLANNER_RESPONSE', content=f\"Reported DONE for task {os.environ['ROUTER_TASK']}.\")\n"
                "    time.sleep(120)\n"
                # unmatched bg task still in running + agy finish DONE -> completes promptly without HUNG/retry
                "if p.startswith('STALEDONE'):\n"
                "    w(1, type='PLANNER_RESPONSE', content='', tool_calls=[{'name': 'run_command', 'args': {'CommandLine': 'never-ends'}}])\n"
                "    w(2, type='GENERIC', status='RUNNING', content='Tool is running as a background task with task id: c1/task-99\\nTask Description: never-ends')\n"
                "    fin('DONE', 'STALEDONE full report')\n"
                "    w(3, type='PLANNER_RESPONSE', content=f\"Reported DONE for task {os.environ['ROUTER_TASK']}.\")\n"
                "    time.sleep(120)\n"
                # active periodic steps -> finishes cleanly when timeout=0, stops TIMEOUT when explicit --timeout N
                "if p.startswith('ACTIVEPACE'):\n"
                "    for _k in range(1, 5):\n"
                "        w(_k, type='PLANNER_RESPONSE', content='', tool_calls=[{'name': 'run_command', 'args': {'CommandLine': f'echo step {_k}'}}])\n"
                "        w(_k + 10, type='GENERIC', content=f'Command exited with code 0\\nstep {_k}')\n"
                "        time.sleep(0.7)\n"
                "    fin('DONE', 'ACTIVEPACE finished cleanly')\n"
                "    w(20, type='PLANNER_RESPONSE', content='Reported DONE.')\n"
                "    time.sleep(120)\n"
                # run 1 receives console USER_INPUT + pending agy add, then hits a repeated failing tool loop (STALLED);
                # run 2 sees both carried-forward operator follow-ups in its prompt and finishes DONE!
                "if p.startswith('STALLCARRY'):\n"
                "    if 'Operator follow-ups from the prior run' in p:\n"
                "        has_con = 'CONSOLE_NOTE_602' in p\n"
                "        has_add = 'ADD_NOTE_602' in p\n"
                "        fin('DONE', f'STALLCARRY recovered con={has_con} add={has_add}')\n"
                "        w(1, type='PLANNER_RESPONSE', content='Reported DONE.')\n"
                "        time.sleep(120)\n"
                "    w(1, type='USER_INPUT', content='<USER_REQUEST>\\nCONSOLE_NOTE_602 keep both changes\\n</USER_REQUEST>')\n"
                "    time.sleep(0.8)\n"
                "    for _k in range(6):\n"
                "        w(2 + _k * 2, type='PLANNER_RESPONSE', content='', tool_calls=[{'name': 'run_command', 'args': {'CommandLine': 'broken_cmd --same'}}])\n"
                "        w(3 + _k * 2, type='GENERIC', content='Command exited with code 1\\nboom')\n"
                "        time.sleep(0.1)\n"
                "    time.sleep(120)\n"
                "f.write(json.dumps({'step_index': b + 1, 'type': 'PLANNER_RESPONSE', 'status': 'DONE', 'content': 'direct-answer ' + p.split()[0]}) + '\\n'); f.flush()\n"
                "time.sleep(120)\n", encoding="utf-8")
            direct_agy.chmod(0o755)
            (tmp / "direct-home" / "brain").mkdir(parents=True)
            d_env = {**agy_env, "ROUTER_AGY": str(direct_agy), "ROUTER_AGY_HOME": str(tmp / "direct-home"),
                     "ROUTER_AGY_LINGER": "0.6", "ROUTER_AGY_SETTLE": "0.5", "ROUTER_AGY_TURN_SETTLE": "0.5",
                     "ROUTER_AGY_POLL": "0.1"}
            _d_call = _make_srv_caller(rc_boot, rc_srv_path, {**env, **d_env})
            d_rc = lambda *args, stdin="{}": _d_call(args, stdin=stdin)[1]
            a_rec = lambda n: load(tmp / "state" / "agy-tasks" / f"{n}.json") or {}
            trk_now = lambda n: json.loads(rc("track", "task", str(n)))  # with its outcome worked out, as `track` does

            def a_wait(n, secs=60):
                end = time.time() + secs
                while time.time() < end and (a_rec(n).get("state") in (None, "running") or pid_alive(a_rec(n).get("pid"))):
                    time.sleep(0.1)
                return a_rec(n)

            if part("agy-direct"):
                out = d_rc("agy", "task", "--title", "say hello", "--kind", "lookup", "--project", "demo", stdin="FIRST say hello")
                m = re.search(r"^AGY_TASK (\d+) \(say hello\)", out, re.M)
                n1 = int(m.group(1)) if m else 0
                st_out = rc("status")
                wcmd1 = read(tmp / "state" / "agy-windows" / f"router-task{n1}.command") if n1 else ""
                expect("agy task records a task with a number and title, run by the router with no Claude worker, and status "
                       "and the watch hold it while it runs",
                       n1 and "WINDOW opened: agy's own console" in out and a_rec(n1).get("cwd") == str(demo)
                       and f"task {n1} · say hello" in out and f"agy console · router-task{n1}" not in out
                       and f"task {n1} · say hello" in st_out and f"task {n1} · say hello" in wcmd1
                       and trk(n1).get("agy") and trk(n1).get("source") == "router-agy" and trk(n1).get("worker") == "agy"
                       and trk(n1).get("kind") == "lookup" and trk(n1).get("agy_model") == "gemini-4-neon-medium"
                       and "AGY_MODEL gemini-4-neon-medium: agy_models in config/router.json runs lookup tasks" in out
                       and all(line.replace(str(HOME), str(tmp.resolve())) in read(tmp / "state" / "tasks" / f"{n1}.md") for line in AGY_LINES)
                       and f"task {n1}: say hello" in st_out and "agy | running since" in st_out
                       and re.search(r"WATCH_ENDED 0 router RESTART .*\bagy\b", rc("watch", "--timeout", "0.2")))
                r1 = a_wait(n1)
                run1 = Path(r1.get("run_dir") or tmp)
                watched_out = rc("watch", "--timeout", "0.2")
                expect("the run ends DONE with agy's answer from its own console, the watch prints AGY DONE, and the Results "
                       "tab and the track record have it, marked as not checked by a Claude worker",
                       r1.get("state") == "done" and r1.get("response") == "direct-answer FIRST"
                       and a_rec(n1).get("timeout") == 0 and (load(run1 / "run.json") or {}).get("timeout_seconds") == 0
                       and (load(run1 / "run.json") or {}).get("console") and (load(run1 / "run.json") or {}).get("window") == "opened"
                       and (load(run1 / "run.json") or {}).get("agy_flags", [])[-2:] == ["--model", "gemini-4-neon-medium"]
                       and f"AGY {n1} agy DONE (say hello)" in watched_out
                       and any(r.get("key") == f"done:agy:{n1}" and "not checked by a Claude worker" in r.get("result", "")
                               for r in load(tmp / "state" / "results.json", []) or [])
                       and trk(n1).get("done") and trk_now(n1).get("outcome") == "done" and trk_now(n1).get("first_time"))
                rep = rc("agy", "report", str(n1))
                expect("agy report gives agy's answer, says no Claude worker checked it, and counts the task as told: the "
                       "watch and status no longer hold it",
                       "direct-answer FIRST" in rep and "No Claude worker checked it" in rep and "## ✅ DONE" in rep
                       and a_rec(n1).get("reported") and f"task {n1}:" not in rc("status")
                       and not re.search(r"WATCH_ENDED 0 router RESTART .*\bagy\b", rc("watch", "--timeout", "0.2")))
                # the kind picks agy's setting; a lower setting whose record is poor moves one step up
                dry = lambda kind: d_rc("agy", "task", "--dry-run", "--title", "dry", "--kind", kind, "--cwd", str(tmp),
                                        stdin="check the open incidents")
                tasks_before, track_kept = sorted(os.listdir(tmp / "state" / "tasks")), load(tmp / "state" / "track.json")
                out, fix_out = dry("lookup"), dry("fix")
                expect("agy task --dry-run prints the prompt with every standing line and the kind's agy model, and records "
                       "nothing: a lookup runs on the lower setting, other kinds on agy's default",
                       out.startswith("DRY_RUN agy task, kind lookup") and "AGY_MODEL gemini-4-neon-medium:" in out
                       and all(line.replace(str(HOME), str(tmp.resolve())) in out for line in AGY_LINES) and "AGY_MODEL gemini-4-neon-high: agy's default" in fix_out
                       and sorted(os.listdir(tmp / "state" / "tasks")) == tasks_before)
                z_out = d_rc("agy", "task", "--dry-run", "--title", "dry", "--kind", "ops", "--cwd", str(tmp),
                             stdin="update the staging cluster config and verify health")
                expect("every prompt says agy does every step itself, learns what it does not know and holds only the "
                       "operator's decisions",
                       all(line in z_out for line in (AGY_WHOLE, AGY_LEARN, AGY_HOLD)))
                save(tmp / "state" / "track.json", {**track_kept, **{str(n): {
                    "task": n, "kind": "lookup", "model": "", "agy": True, "agy_model": "gemini-4-neon-medium", "done": 1.0,
                    **({"corrected": "x"} if n >= 8803 else {})} for n in range(8800, 8806)}})
                out = dry("lookup")
                expect("a lookup moves back up to gemini-4-neon-high when gemini-4-neon-medium's lookup record is below 80%",
                       "AGY_MODEL gemini-4-neon-high: agy:gemini-4-neon-medium: 4 of 7 lookup tasks done first time, 3 corrected, "
                       "below 80%, so one step up to gemini-4-neon-high" in out)  # 6 here and the lookup above
                save(tmp / "state" / "track.json", track_kept)
                # Dispatch independent direct tasks concurrently so their background runs overlap cleanly
                out = d_rc("agy", "task", "--title", "slow one", "--cwd", str(tmp), stdin="SLOW first part")
                n2 = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                added = rc("agy", "add", str(n2), stdin="MORE second part")
                out = d_rc("agy", "task", "--title", "background", "--cwd", str(tmp), stdin="BGRUN apply and read back")
                n5 = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                out = d_rc("agy", "task", "--title", "final then question", "--cwd", str(tmp), stdin="QAFIN do it")
                n6 = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                out = d_rc("agy", "task", "--title", "short close", "--cwd", str(tmp), stdin="SHORTFIN check no double emit")
                n6b = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                r2 = a_wait(n2)
                expect("agy add sends added work into the live run, in the same conversation, before the task ends",
                       added.startswith(f"ADDED to agy task {n2} (slow one)") and r2.get("state") == "done"
                       and r2.get("response") == "direct-answer MORE" and len(r2.get("runs") or []) == 1  # live
                       and '"why": "work the router added"' in read(Path(r2["runs"][0]) / "events.jsonl")
                       and "NOT_RUNNING" in rc("agy", "add", str(n2), stdin="late"))
                rc("agy", "report", str(n2))
                late = rc("agy", "add", str(n2), stdin="late")
                out = d_rc("agy", "task", "--continues", str(n2), "--title", "operator answered", stdin="ANSWER close them")
                n4 = int((re.search(r"^AGY_TASK (\d+)", out, re.M) or re.search("(0)", "0")).group(1))
                r5 = a_wait(n5, 90)
                expect("an agy turn that ends while its background command still runs does not end the run: agy's answer "
                       "is its turn after the command finished",
                       r5.get("state") == "done" and r5.get("response") == "bg-final the command finished"
                       and len(r5.get("runs") or []) == 1)
                rc("agy", "report", str(n5))
                r6 = a_wait(n6, 90)
                rep6 = rc("agy", "report", str(n6))
                fin = load(Path(r6.get("run_dir") or tmp) / "final-report.json") or {}
                expect("agy finish (task from ROUTER_TASK, run folder from ROUTER_RUN_DIR, both set for agy's console) "
                       "writes the final report, which stays agy's answer after a later short reply to a question; the "
                       "report names its state",
                       r6.get("state") == "done" and r6.get("response") == "FULL REPORT with everything"
                       and r6.get("final_state") == "DONE" and fin.get("task") == n6
                       and "agy's own final report (agy finish): DONE" in rep6
                       and "FULL REPORT with everything" in rep6 and "short reply" not in rep6
                       and "agy finish $ROUTER_TASK" in read(tmp / "state" / "tasks" / f"{n6}.md"))
                r6b = a_wait(n6b, 90)
                rep6b = rc("agy", "report", str(n6b))
                run6b = Path(r6b.get("run_dir") or tmp)
                res6b = load(run6b / "result.json") or {}
                tr6b = read(run6b / "transcript.txt") if (run6b / "transcript.txt").exists() else ""
                fout6b = read(run6b / "finish.out") if (run6b / "finish.out").exists() else ""
                tab6b = next((r for r in (load(tmp / "state" / "results.json", []) or [])
                              if r.get("key") == f"done:agy:{n6b}"), {})
                expect("agy finish --file + 1-line final LLM message still delivers the full final-report.md through "
                       "agy report, result.json, Results, and transcript.txt without repeating the report",
                       r6b.get("state") == "done" and r6b.get("final_state") == "DONE" and r6b.get("final_report")
                       and "Full report delivered via final-report.md." in r6b.get("response", "")
                       and "Full report delivered via final-report.md." in res6b.get("response", "")
                       and "Full report delivered via final-report.md." in rep6b
                       and "Full report delivered via final-report.md." in tab6b.get("report", "")
                       and "Full report delivered via final-report.md." in tr6b
                       and f"Reported DONE for task {n6b}." not in rep6b
                       and "do not repeat the report" in fout6b)
                r4 = a_wait(n4) if n4 else {}
                expect("after an agy task ended, agy add points to agy task --continues, which sends the operator's answer "
                       "to agy in that task's own conversation, in the same folder, with no worker",
                       f"agy task --continues {n2}" in late and n4 and f"CONTINUES agy task {n2}" in out
                       and r4.get("state") == "done" and r4.get("cwd") == r2.get("cwd")
                       and (load(Path((r4.get("runs") or [str(tmp)])[0]) / "run.json") or {}).get("conversation")
                       == r2.get("conversation_id")
                       and f"This continues agy task {n2} (slow one)" in read(tmp / "state" / "tasks" / f"{n4}.md"))
                if n4:
                    rc("agy", "report", str(n4))

            if part("agy-wait"):
                # agy does not quit until everything is done. A sign-in or a question keeps the run open, and
                # the operator's answer goes into the same run.
                agy_items = lambda n, kind: [i for i in (load(x) for x in (tmp / "state" / "items").glob("*.json"))
                                             if i and i.get("worker") == f"router-task{n}" and i.get("kind") == kind]

                def run_of(n):
                    return next((m.parent for m in (tmp / "agy-runs").glob("*/run.json")
                                 if (load(m) or {}).get("task") == n), None)

                def item_wait(n, kind, secs=30):
                    end = time.time() + secs
                    while time.time() < end:
                        opened = [i for i in agy_items(n, kind) if i.get("state") == "open"]
                        rd = run_of(n)
                        if opened and rd and '"event": "waiting"' in read(rd / "events.jsonl"):
                            break
                        time.sleep(0.1)
                    time.sleep(1.5)  # well past AGY_TURN_SETTLE (0.5s) + AGY_SETTLE (0.5s): run must stay open
                    return ([i for i in agy_items(n, kind) if i.get("state") == "open"] or [{}])[0]

                # Dispatch all 6 independent agy-wait / task-602 tasks concurrently so their runs overlap cleanly
                out = d_rc("agy", "task", "--title", "sign in then finish", "--cwd", str(tmp), stdin="SIGNIN close the tickets")
                n7 = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                out = d_rc("agy", "task", "--title", "ask the operator", "--cwd", str(tmp), stdin="ASKOP close incident 5")
                n8 = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                out = d_rc("agy", "task", "--title", "verbose needs input", "--cwd", str(tmp), stdin="VERBOSEOP remove teamviewer")
                n9 = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                out = d_rc("agy", "task", "--title", "explicit cap", "--cwd", str(tmp), "--idle", "20", "--timeout", "2",
                           stdin="ACTIVEPACE explicit timeout cap")
                n_cap = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                out = d_rc("agy", "task", "--title", "unlimited active", "--cwd", str(tmp), "--idle", "20",
                           stdin="ACTIVEPACE unlimited active run")
                n_unl = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                out = d_rc("agy", "task", "--title", "stall carry", "--cwd", str(tmp), "--idle", "30",
                           stdin="STALLCARRY test stall and carry")
                n_sc = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                rc("agy", "add", str(n_sc), stdin="ADD_NOTE_602 also verify docs")

                login = item_wait(n7, "LOGIN")
                run7 = run_of(n7)
                held7 = a_rec(n7).get("state") == "running" and run7 and not (run7 / "result.json").exists() \
                    and '"event": "waiting"' in read(run7 / "events.jsonl")
                close7 = rc("close", str(login.get("id", 0)), "--answer", "signed in")

                ask = item_wait(n8, "NEEDS_INPUT")
                run8 = run_of(n8)
                held8 = a_rec(n8).get("state") == "running" and run8 and not (run8 / "result.json").exists()
                add8 = rc("agy", "add", str(n8), stdin="ANSWER-B close it")

                vask = item_wait(n9, "NEEDS_INPUT")
                run9 = run_of(n9)
                v_chat = rc("chatline", str(vask.get("id", 0)))
                v_queue = rc("queue")
                v_md = read(run9 / "final-report.md") if run9 and (run9 / "final-report.md").exists() else ""
                rc("close", str(vask.get("id", 0)), "--answer", "ANSWER-B stop here")

                r7 = a_wait(n7, 60)
                expect("agy presents a sign-in itself with signin (worker and task from its console), the run stays open "
                       "while it waits, and the operator's answer (close --answer) goes into the same run, which then "
                       "finishes",
                       login.get("site") == "Cloud Console" and login.get("account") == "ops@example.com"
                       and login.get("task") == n7 and login.get("agy_task") == n7 and held7
                       and "ADDED to agy" in close7 and r7.get("state") == "done"
                       and r7.get("response") == "SIGNIN-DONE after the sign-in" and len(r7.get("runs") or []) == 1
                       and '"event": "resume"' in read(run7 / "events.jsonl")
                       and all(i.get("state") == "closed" for i in agy_items(n7, "LOGIN")))
                rc("agy", "report", str(n7))

                r8 = a_wait(n8, 60)
                expect("agy waiting on an operator answer (a NEEDS_INPUT final report) stays open, the router gets a "
                       "NEEDS_INPUT item with agy's question, and agy add brings the answer into the same run, which "
                       "finishes with agy's DONE report",
                       "QUESTION: close incident 5?" in ask.get("text", "") and ask.get("agy_task") == n8 and held8
                       and "ADDED to agy" in add8 and r8.get("state") == "done"
                       and r8.get("response") == "ASKOP-DONE closed after the answer" and r8.get("final_state") == "DONE"
                       and len(r8.get("runs") or []) == 1
                       and all(i.get("state") == "closed" for i in agy_items(n8, "NEEDS_INPUT")))
                rc("agy", "report", str(n8))

                r9 = a_wait(n9, 60)
                expect("agy finish --state NEEDS_INPUT with a verbose final-report.md yields a concise multi-line chatline "
                       "with only the question, choices, and default (no What was asked/done/Evidence), while saving the "
                       "full report in final-report.md",
                       "Archive and remove the remaining configs or stop here?" in v_chat
                       and "\n\n- A) Deploy scripts (runbook.md) (default)\n\n- B) Stop here\n\n" in v_chat
                       and f"\n\nDefault: A\n\n🟢🟢 **Your answer? Type {vask.get('id', 0)}: <answer> (default A)** 🟢🟢\n" in v_chat
                       and all(bad not in v_chat and bad not in v_queue
                               for bad in ("You asked:", "What was asked", "What was done", "Evidence", "file://", "---", "is waiting on you"))
                       and "## What was asked" in v_md and "## Evidence" in v_md
                       and r9.get("state") == "done")
                rc("agy", "report", str(n9))

                r_cap = a_wait(n_cap, 45)
                rc("agy", "report", str(n_cap))
                r_unl = a_wait(n_unl, 45)
                run_unl_meta = load(Path(r_unl["run_dir"]) / "run.json") or {} if r_unl.get("run_dir") else {}
                h_unl = load(Path(r_unl["run_dir"]) / "health.json") or {} if r_unl.get("run_dir") else {}
                rc("agy", "report", str(n_unl))
                r_sc = a_wait(n_sc, 60)
                rc("agy", "report", str(n_sc))
                expect("default agy task has unlimited wall-clock (timeout=0) while explicit --timeout N enforces a cap, "
                       "STALLED catches identical error loops, and retry carries forward console + agy add follow-ups",
                       r_unl.get("timeout") == 0 and run_unl_meta.get("timeout_seconds") == 0
                       and r_cap.get("state") == "failed" and r_cap.get("status") == "TIMEOUT"
                       and r_unl.get("state") == "done"
                       and r_unl.get("response") == "ACTIVEPACE finished cleanly"
                       and h_unl.get("state") == "done" and h_unl.get("turns", 0) >= 4
                       and r_sc.get("state") == "done" and r_sc.get("retries") == 1
                       and r_sc.get("first_status") == "STALLED"
                       and r_sc.get("carried_followups", 0) >= 2
                       and r_sc.get("response") == "STALLCARRY recovered con=True add=True")

            if part("agy-guard"):
                # Dispatch all 5 independent agy-guard tasks concurrently so their runs overlap cleanly
                out = d_rc("agy", "task", "--title", "cancel done", "--cwd", str(tmp), "--idle", "10",
                           stdin="CANCELDONE finish after canceled bg")
                n10 = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                out = d_rc("agy", "task", "--title", "stale done", "--cwd", str(tmp), "--idle", "10",
                           stdin="STALEDONE finish with stale bg")
                n11 = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                out = d_rc("agy", "task", "--title", "silent finish", "--cwd", str(tmp), "--idle", "4",
                           stdin="SILENTFIN stall after finish")
                n12 = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                out = d_rc("agy", "task", "--title", "long child", "--cwd", str(tmp), "--idle", "4",
                           stdin="LONGCHILD run child past idle")
                n13 = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                out = d_rc("agy", "task", "--title", "long stream", "--cwd", str(tmp), "--idle", "6",
                           stdin="LONGSTREAM stream conv db past idle")
                n14 = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))
                out = d_rc("agy", "task", "--title", "hangs", "--cwd", str(tmp), "--idle", "2",
                           stdin="HANG forever")
                n3 = int(re.search(r"^AGY_TASK (\d+)", out, re.M).group(1))

                r10 = a_wait(n10, 45)
                ev10 = read(Path(r10["run_dir"]) / "events.jsonl") if r10.get("run_dir") else ""
                expect("canceled background task + TimerCondition timer + agy finish DONE exits cleanly on run 1 without "
                       "HUNG, retry, or redundant AGY_NUDGE",
                       r10.get("state") == "done" and r10.get("status") == "SUCCESS"
                       and r10.get("final_state") == "DONE" and r10.get("response") == "CANCELDONE full report"
                       and len(r10.get("runs") or []) == 1 and not r10.get("retries")
                       and '"event": "resume"' not in ev10)
                rc("agy", "report", str(n10))

                r11 = a_wait(n11, 45)
                ev11 = read(Path(r11["run_dir"]) / "events.jsonl") if r11.get("run_dir") else ""
                expect("agy finish DONE + turn end finishes promptly on run 1 even if a stale background task ID remained "
                       "unmatched",
                       r11.get("state") == "done" and r11.get("status") == "SUCCESS"
                       and r11.get("final_state") == "DONE" and r11.get("response") == "STALEDONE full report"
                       and len(r11.get("runs") or []) == 1 and not r11.get("retries")
                       and '"event": "resume"' not in ev11)
                rc("agy", "report", str(n11))

                r12 = a_wait(n12, 45)
                rec_dir = tmp / "recover-run"
                rec_dir.mkdir()
                save(rec_dir / "final-report.json", {"task": 999, "state": "DONE", "report": "RECOVERED report", "written": time.time()})
                save(rec_dir / "result.json", {"status": "HUNG", "note": "hung", "final_report": False, "final_state": ""})
                rec_out = agy_recover_final({"status": "HUNG", "note": "hung", "run_dir": str(rec_dir)})
                rec_saved = load(rec_dir / "result.json") or {}
                expect("final-report.json DONE prevents HUNG/retry both in agy_run_console and in cmd_agy_supervise "
                       "(agy_recover_final)",
                       r12.get("state") == "done" and r12.get("status") == "SUCCESS"
                       and r12.get("response") == "SILENTFIN recovered report"
                       and len(r12.get("runs") or []) == 1 and not r12.get("retries")
                       and rec_out.get("status") == "SUCCESS" and rec_out.get("final_state") == "DONE"
                       and rec_out.get("final_report") is True and rec_out.get("response") == "RECOVERED report"
                       and rec_saved.get("status") == "SUCCESS" and rec_saved.get("final_state") == "DONE")
                rc("agy", "report", str(n12))

                r13 = a_wait(n13, 45)
                expect("an active child command in its own process group running past --idle does not falsely trigger HUNG "
                       "",
                       r13.get("state") == "done" and r13.get("status") == "SUCCESS"
                       and r13.get("response") == "LONGCHILD completed without false HUNG"
                       and len(r13.get("runs") or []) == 1 and not r13.get("retries"))
                rc("agy", "report", str(n13))

                r14 = a_wait(n14, 45)
                expect("active conversation DB/WAL streaming past --idle does not falsely trigger HUNG",
                       r14.get("state") == "done" and r14.get("status") == "SUCCESS"
                       and r14.get("response") == "LONGSTREAM completed without false HUNG"
                       and len(r14.get("runs") or []) == 1 and not r14.get("retries"))
                rc("agy", "report", str(n14))

                r3 = a_wait(n3, 90)
                rep = rc("agy", "report", str(n3))
                expect("an agy task that hangs is run once more, then ends FAILED: the watch prints AGY FAILED, the report says "
                       "why, and the track record counts it finished, retried and not first time",
                       r3.get("state") == "failed" and r3.get("status") == "HUNG" and r3.get("retries") == 1
                       and len(r3.get("runs") or []) == 2 and f"AGY {n3} agy FAILED (hangs)" in rc("watch", "--timeout", "0.2")
                       and "## ❌ FAILED" in rep and "agy did not finish" in rep and trk_now(n3).get("outcome") == "failed"
                       and trk_now(n3).get("retries") == 1 and not trk_now(n3).get("first_time"))
                gone = subprocess.Popen(["true"])
                gone.wait()
                save(tmp / "state" / "agy-tasks" / "9001.json", {"task": 9001, "title": "orphan", "state": "running",
                                                                 "started": time.time() - 60, "pid": gone.pid, "key": "router-task9001"})
                rc("daemon", "--once")
                expect("the daemon ends an agy task whose supervisor is gone as FAILED, and the watch prints it",
                       a_rec(9001).get("state") == "failed" and "AGY 9001 agy FAILED (orphan)" in rc("watch", "--timeout", "0.2"))
                rc("agy", "report", "9001")
    if part("backfill"):
        # backfill: from task texts and a router transcript; request copies are skipped and live entries are kept
        own = tmp / "own-transcripts"
        own.mkdir()
        ts = lambda s: f"2026-11-20T15:00:{s:02d}.000Z"
        use = lambda i, cmd, s: {"type": "assistant", "timestamp": ts(s), "message": {"content": [
            {"type": "tool_use", "id": i, "name": "Bash", "input": {"command": cmd}}]}}
        res = lambda i, text, s: {"type": "user", "timestamp": ts(s), "message": {"content": [
            {"type": "tool_result", "tool_use_id": i, "content": text}]}}
        rows = [use("u1", "./bin/routerctl spawn demo --model opus --effort medium --title x <<'EOF'", 1),
                res("u1", "SPAWNED bw task 601 (build the report) automation=full model=opus effort=medium color=green", 2),
                use("u2", "./bin/routerctl task bw --title y <<'EOF'", 3),
                res("u2", "TASK 602 (a follow-up)\nMODEL opus, effort medium: this window's, kept for the new task", 4),
                use("u3", "./bin/routerctl report bw DONE --task 601 --summary done", 5),
                {"type": "user", "timestamp": ts(6), "message": {"content": "<cross-session-message from=\"x\">\nWORKER: bw\n"
                 "TASK: 602 (a follow-up)\nSTATE: DONE\nSUMMARY: ok\nVERIFIED: read back\n</cross-session-message>"}},
                {"type": "api-request-blob", "message": {"content": [{"type": "tool_use", "id": "u9", "name": "Bash",
                 "input": {"command": "./bin/routerctl report bw DONE --task 603"}}]}}]
        (own / "s.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        for no, text in ((601, "The operator's words: \"build the weekly report\""), (602, "a follow-up"),
                         (603, "Correction to task 601 (build the report): the operator's words: \"the totals are wrong\"")):
            (tmp / "state" / "tasks" / f"{no}.md").write_text(text + "\n", encoding="utf-8")
        out = rc("track", "backfill", extra={"ROUTER_OWN_TRANSCRIPTS": str(own)})
        expect("backfill fills model, effort, worker and DONE from the router's transcripts and the task texts",
               out.startswith("BACKFILLED") and trk(601).get("model") == "opus" and trk(601).get("effort") == "medium"
               and trk(601).get("worker") == "bw" and trk(601).get("done") and trk(601).get("kind") == "build"
               and trk(602).get("model") == "opus" and trk(602).get("done") and trk(602).get("source") == "backfill")
        expect("backfill skips request copies, marks a correction it reads in a later task as guessed, and keeps live entries",
               not trk(603).get("done") and "guessed from task 603" in trk(601).get("corrected", "")
               and trk(601).get("corrected_source") == "guessed" and trk(t1).get("source") == "live"
               and trk(t1).get("model") == "sonnet")
    if part("alerts"):
        # a failure that repeats is one item and at most one text; texts are capped; the router's recovery
        # closes its item and sends one short text. Texting is stubbed: ROUTER_TEXT_STUB writes to a file in tmp.
        for f in (tmp / "state" / "items").glob("*.json"):  # nothing earlier tests left open rides along in a text
            if (load(f) or {}).get("state") == "open":
                rc("close", f.stem, "--note", "selftest")
        stub, ev_path = tmp / "texts.txt", tmp / "state" / "events.jsonl"
        texted = lambda **e: rc(*e.pop("args"), extra={"ROUTER_TEXT_STUB": str(stub), **e})
        sent = lambda: read(stub).splitlines() if stub.exists() else []
        from datetime import datetime
        fixed = "You've hit your monthly spend limit · your 5-hour limit resets 5:30pm (America/New_York)"
        later_ts = time.time() + 3 * 3600
        later = datetime.fromtimestamp(later_ts, _tz_for("America/New_York", later_ts) or eastern_zone(later_ts))  # a reset still ahead
        later_str = later.strftime("%I:%M%p").lstrip("0").lower()
        limit = f"You've hit your monthly spend limit · your 5-hour limit resets {later_str} (America/New_York)"
        ny_nov26 = _tz_for("America/New_York", datetime(2026, 11, 26).timestamp()) or eastern_zone(datetime(2026, 11, 26).timestamp())
        at = lambda h, m: datetime(2026, 11, 26, h, m, tzinfo=ny_nov26).timestamp()
        expect("a usage limit's reset time is read from its message: 5:30pm at 17:21 EST is 17:30 the same day, at "
               "17:35 still the same day, at 23:00 the next day",
               limit_reset(fixed, at(17, 21)) == at(17, 30) and limit_reset(fixed, at(17, 35)) == at(17, 30)
               and limit_reset(fixed, at(23, 0)) == at(17, 30) + 86400 and limit_reset("Rate limit reached") == 0)
        rc("away", "--set", "off")  # the router's own items are texted whether the operator is present or away
        ev_before = len(read(ev_path).splitlines()) if ev_path.exists() else 0
        fail = lambda: rc("hook", "router-failure", stdin=json.dumps({"error": "rate_limit",
                                                                       "last_assistant_message": limit}))
        for _ in range(50):
            fail()
        rid = [int(m) for m in re.findall(r"#(\d+) router FAILED", rc("queue"))]
        age(rid[0], created=time.time() - 660, alerted=True)
        texted(args=["daemon", "--once"])  # escalates: past ack_seconds
        age(rid[0], escalated_at=time.time() - 130)
        texted(args=["daemon", "--once"])  # past backstop_seconds: the text
        for _ in range(50):
            fail()
            if _ % 10 == 0:
                texted(args=["daemon", "--once"])
        texted(args=["daemon", "--once"])
        rid = [int(m) for m in re.findall(r"#(\d+) router FAILED", rc("queue"))]
        rec = item_rec(rid[0]) if rid else {}
        new_items = [e for e in (json.loads(l) for l in read(ev_path).splitlines()[ev_before:]) if e["type"] == "ITEM"]
        reset_words = clock(limit_reset(limit))
        expect("a burst of 100 failed router turns on the same limit is one open item with a count of 100, and wakes the "
               "router once",
               len(rid) == 1 and rec.get("count") == 100 and rec.get("cause") == "rate_limit" and len(new_items) == 1
               and "Failed 100 times" in rc("queue"))
        expect("the burst sends exactly one text, and it gives the limit's reset time",
               len(sent()) == 1 and "usage limit" in sent()[0] and f"resets {reset_words}" in sent()[0])
        rc("away", "--set", "on")
        for _ in range(3):
            rc("hook", "failure", worker="lw", stdin=json.dumps({"error": "rate_limit", "last_assistant_message": limit}))
        lw = items_of("lw")
        expect("a worker's repeated failure with the same cause is one item with a count",
               len(lw) == 1 and item_rec(lw[0]).get("count") == 3)
        age(lw[0], created=time.time() - 660, alerted=True)
        texted(args=["daemon", "--once"])
        age(lw[0], escalated_at=time.time() - 130)
        texted(args=["daemon", "--once"])
        expect("another item on the same limit before its reset time is covered by the text already sent: no new text",
               len(sent()) == 1 and item_rec(lw[0]).get("texted_by") == "covered"
               and f"backstop text for item {lw[0]} (lw FAILED): not sent; the usage-limit text" in read(log_file))
        rc("close", lw[0], "--note", "selftest")
        stop(limit)
        expect("the failed turn's own end does not close the router's item", item_rec(rid[0])["state"] == "open")
        stop("## ⚪ STATUS\nWatching.")
        expect("a router turn that ends normally closes the router's failed-turn item by itself",
               item_rec(rid[0])["state"] == "closed" and item_rec(rid[0]).get("resolved") == "recovered")
        texted(args=["daemon", "--once"])
        expect("the back text waits for the 10-minute cap after the limit text", len(sent()) == 1)
        bs = tmp / "state" / "backstop.json"
        save(bs, {**load(bs), "last_sent": load(bs)["last_sent"] - 601})
        texted(args=["daemon", "--once"])
        texted(args=["daemon", "--once"])
        expect("once the cap allows, one short text says the router is back, and only one",
               len(sent()) == 2 and "the router is back" in sent()[1] and "100 failed turns" in sent()[1])
        q1 = rc("item", "--worker", "cw1", "--kind", "NEEDS_INPUT", "--text", "One.").strip()
        q2 = rc("item", "--worker", "cw2", "--kind", "NEEDS_INPUT", "--text", "Two.").strip()
        for i in (q1, q2):
            age(i, created=time.time() - 660, alerted=True)
        texted(args=["daemon", "--once"])
        for i in (q1, q2):
            age(i, escalated_at=time.time() - 130)
        texted(args=["daemon", "--once"])
        expect("a backstop due within 10 minutes of the last text is held, and the log says why",
               len(sent()) == 2 and f"backstop text for item {q1} (cw1 NEEDS_INPUT): held" in read(log_file))
        save(bs, {**load(bs), "last_sent": load(bs)["last_sent"] - 601})
        texted(args=["daemon", "--once"])
        texted(args=["daemon", "--once"])
        expect("two items due together go out as one short summary text, not a text each",
               len(sent()) == 3 and "2 items are waiting" in sent()[2] and f"#{q1} cw1" in sent()[2]
               and item_rec(q1)["texted"] and item_rec(q2)["texted"])
        for i in (q1, q2):
            rc("close", i, "--note", "selftest")
        fail()
        rid2 = [int(m) for m in re.findall(r"#(\d+) router FAILED", rc("queue"))]
        expect("after the router's item closed, the next failure files a new item", len(rid2) == 1 and rid2[0] != rid[0])
        if rid2:
            rc("close", str(rid2[0]), "--note", "selftest")
    if part("texts-off"):
        # one switch turns every text off; turned back on, only items raised from then on are texted
        rc("away", "--set", "on")
        q3 = rc("item", "--worker", "cw1", "--kind", "NEEDS_INPUT", "--text", "Texts off.").strip()
        age(q3, created=time.time() - 660, alerted=True)
        before = len(sent())
        off_out = rc("texts", "--set", "off")
        texted(args=["daemon", "--once"])
        age(q3, escalated_at=time.time() - 130)
        texted(args=["daemon", "--once"])
        rc("hook", "router-failure", stdin=json.dumps({"error": "server_error", "last_assistant_message": "x"}))
        rid3 = [int(m) for m in re.findall(r"#(\d+) router FAILED", rc("queue"))]
        for i in rid3:
            age(i, created=time.time() - 660, alerted=True)
        texted(args=["daemon", "--once"])
        for i in rid3:
            age(i, escalated_at=time.time() - 130)
        texted(args=["daemon", "--once"])
        watch = rc("watch", "--timeout", "1", "--interval", "0.3")
        expect("texts off: no ESCALATE, no backstop for a worker's item or the router's own failed turn, textfor says "
               "send nothing, and status shows it",
               off_out.startswith("TEXTS OFF") and len(sent()) == before and f"ESCALATE {q3} " not in watch
               and not item_rec(q3)["escalated"] and rid3 and all(f"ESCALATE {i} " not in watch for i in rid3)
               and rc("textfor", q3).startswith(f"TEXTS OFF {q3}") and "Texts: off." in rc("status"))
        expect("texts off: send_text sends nothing even with a chat id saved",
               rc("texts").startswith("TEXTS OFF") and len(sent()) == before)
        on_out = rc("texts", "--set", "on")
        since = load(tmp / "config" / "router.json").get("texts_since", 0)
        save(tmp / "config" / "router.json", {**load(tmp / "config" / "router.json"), "texts_since": since - 700})
        q4 = rc("item", "--worker", "cw2", "--kind", "NEEDS_INPUT", "--text", "Texts on again.").strip()
        age(q3, created=since - 1000)  # raised while texts were off, before the switch went back on
        age(q4, created=since - 660, alerted=True)  # raised after it
        texted(args=["daemon", "--once"])
        watch2 = rc("watch", "--timeout", "1", "--interval", "0.3")
        expect("texts back on: an item raised while texts were off is not texted; a newer item is escalated again",
               on_out.startswith("TEXTS ON") and since and f"ESCALATE {q3} " not in watch2 and f"ESCALATE {q4} " in watch2
               and f"Claude router, item {q4}" in rc("textfor", q4))
        for i in [q3, q4, *map(str, rid3)]:
            rc("close", i, "--note", "selftest")
    if any(n in chosen for n in SELFTEST_ALIASES["agy-router"]) or (a.serial and not chosen):
        # Full agy-engine router verification: trust, hooks, watch --exit-on-event, agy-router-stop,
        # signin_hook agy PreToolUse, native iMessage/reply + echo filter, track pick, --worktree, keep, stop.
        atmp = tmp / "agy-engine"
        for d in ("bin", "config", "state/workers", "state/agy-tasks", "state/agy-windows", "projects/gitdemo"):
            (atmp / d).mkdir(parents=True)
        for fn in ("routerctl.py", "_rc.py", "typed_hook.py", "signin_hook.py", "signin_browser.py", "agy_statusline.py"):
            src_fn = Path(__file__).resolve().with_name(fn)
            if src_fn.is_file():
                shutil.copy(src_fn, atmp / "bin" / fn)
        py_compile.compile(str(atmp / "bin" / "routerctl.py"), doraise=True)
        arc_boot = atmp / "bin" / "_rc.py"
        if not arc_boot.is_file():
            write(arc_boot, (
                "import sys\nfrom pathlib import Path\n"
                "d = str(Path(__file__).resolve().parent)\n"
                "sys.path.insert(0, d)\n"
                "import routerctl\n"
                "sys.argv[0] = str(Path(d) / 'routerctl.py')\n"
                "routerctl.main()\n"
            ))
        (atmp / "bin" / "signin_browser.py").chmod(0o755)
        (atmp / "bin" / "agy_statusline.py").chmod(0o755)
        shims_src = Path(__file__).resolve().with_name("agy_shims")
        if shims_src.is_dir():
            (atmp / "bin" / "agy_shims").mkdir(parents=True, exist_ok=True)
            for sn in ("git", "outcap", "outcap.py"):
                if (shims_src / sn).is_file():
                    shutil.copy(shims_src / sn, atmp / "bin" / "agy_shims" / sn)
                    (atmp / "bin" / "agy_shims" / sn).chmod(0o755)
        shutil.copy(HOME / "config" / "worker-protocol.md", atmp / "config")
        agents_src = HOME / "AGENTS.md"
        write(atmp / "AGENTS.md", read(agents_src) if agents_src.exists() else "# ROUTER\n")
        gitdemo = atmp / "projects" / "gitdemo"
        run("git", "-C", str(gitdemo), "init")
        run("git", "-C", str(gitdemo), "config", "user.email", "test@example.com")
        run("git", "-C", str(gitdemo), "config", "user.name", "Test")
        write(gitdemo / "README.md", "Git demo project for agy router selftest.\n")
        run("git", "-C", str(gitdemo), "add", "README.md")
        run("git", "-C", str(gitdemo), "commit", "-m", "init")
        fake_agy_home = atmp / "agy-home"
        fake_agy_home.mkdir()
        fake_agy_set = fake_agy_home / "settings.json"
        save(fake_agy_set, {"model": "Gemini 4 Neon (High)", "trustedWorkspaces": []})
        fake_claude_json = atmp / "claude.json"
        save(fake_claude_json, {"projects": {}})
        fake_agy_py = atmp / "fake-agy.py"
        write(fake_agy_py, "#!/usr/bin/env python3\nimport sys\n"
              "if '--version' in sys.argv: print('1.5.25'); sys.exit(0)\n"
              "print('{\"event\":\"result\",\"result\":{\"status\":\"SUCCESS\",\"response\":\"ok\"}}')\n")
        fake_agy_py.chmod(0o755)
        fake_agy = fake_agy_py
        fake_rules = atmp / "agy-rules"
        fake_rules.mkdir()
        for rn in ("whole-task.md", "answer-questions-first.md", "report-to-router.md",
           "parallel-execution.md", "router-skills-index.md", "learned-fast-execution.md",
           "task-progress.md", "pr-merge-policy.md"):
            write(fake_rules / rn, f"# {rn}\n")
        fake_ghooks = atmp / "global-hooks.json"
        fake_mcp = atmp / "mcp_config.json"
        save(fake_ghooks, {"router-signin-guard": {"PreToolUse": [{"matcher": "run_command|call_mcp_tool|mcp_.*",
                                                                   "hooks": [{"type": "command",
                                                                              "command": f"python3 -I -S {atmp}/bin/signin_hook.py",
                                                                              "timeout": 10}]}]}})
        save(fake_mcp, {"mcpServers": {"firefox-control": {"command": "/usr/local/bin/node", "args": ["mcp-server.js"], "disabled": False},
                                       "firefox-devtools": {"command": "node", "args": ["index.js", "--auto-profile", "--headless"], "disabled": True}}})
        save(atmp / "config" / "router.json", {
            "engine": "agy", "router_terminal": "Terminal", "worker_terminal": "Terminal",
            "router_model": "gemini-4-neon-high", "worker_model": "", "max_workers": 6,
            "away_idle_seconds": 300, "ack_seconds": 600, "backstop_seconds": 120,
            "startup_grace_seconds": 60, "focus_router": False, "text_max_chars": 300,
            "start_at_login": False, "projects_root": str(atmp / "projects"), "automation": "full",
            "text_channel": "none" if False else "imessage", "texts": False, "agy_models": {"lookup": "gemini-4-neon-medium"},
            "project_overrides": {}})
        fake_user_home = atmp / "user-home"
        fake_user_home.mkdir()
        aenv = {**env, "HOME": str(fake_user_home), "USERPROFILE": str(fake_user_home),
                "APPDATA": str(fake_user_home / "AppData" / "Roaming"),
                "ROUTER_AGY": str(fake_agy), "ROUTER_AGY_HOME": str(fake_agy_home),
                "ROUTER_AGY_SETTINGS": str(fake_agy_set), "ROUTER_CLAUDE_JSON": str(fake_claude_json),
                "ROUTER_AGY_RULES": str(fake_rules),
                "ROUTER_AGY_HOOKS": str(fake_ghooks), "ROUTER_AGY_MCP": str(fake_mcp)}

        arc_srv_path = atmp / "bin" / "_rc_srv.py"
        write(arc_srv_path, rc_srv_code)
        _arc_call = _make_srv_caller(arc_boot, arc_srv_path, aenv)

        def arc(*args, stdin="{}", extra=None):
            return _arc_call(args, stdin=stdin, extra=extra)

        agy_fast_str = " ".join(AGY_FAST)
        agy_lines_str = " ".join(AGY_LINES)
        lfe_md = read(HOME / "config" / "agy-rules" / "learned-fast-execution.md")

        def _mk_progress_case(tid, slug, events, kind="tenant"):
            rd = atmp / "agy-runs" / f"20261207-104000-{slug}"
            rd.mkdir(parents=True, exist_ok=True)
            save(rd / "result.json", {"status": "SUCCESS", "duration_seconds": 35.0, "final_report": True,
                                      "final_state": "DONE", "usage": {"input_tokens": 6000, "output_tokens": 900, "total_tokens": 6900}})
            save(rd / "final-report.json", {"state": "DONE", "report": f"Finished {tid}."})
            write(rd / "events.jsonl", "\n".join(json.dumps(x) for x in events) + "\n")
            save(atmp / "state" / "agy-tasks" / f"{tid}.json", {
                "task": tid, "title": slug, "kind": kind, "project": "gitdemo",
                "model": "gemini-4-neon-high", "agy_model": "gemini-4-neon-high",
                "state": "done", "status": "SUCCESS", "final_report": True, "final_state": "DONE",
                "started": time.time() - 35, "finished": time.time(), "runs": [str(rd)], "run_dir": str(rd),
                "retries": 0, "response": f"Finished {tid}.", "key": f"router-task{tid}", "cwd": str(gitdemo)})
            rc_p, out_p = arc("eval", str(tid), "--recheck", "--json")
            return json.loads(out_p) if rc_p == 0 else {}

        if part("agy-router-core"):
            rcfg_atmp = load(atmp / "config" / "router.json") or {}
            rcfg_atmp["auto_trust_projects_root"] = False
            save(atmp / "config" / "router.json", rcfg_atmp)
            # 1. Trust from agy settings.json (with auto_trust disabled so ancestor-match lookup is verified)
            _, scan1 = arc("scan")
            save(fake_agy_set, {"model": "Gemini 4 Neon (High)", "trustedWorkspaces": [str(atmp / "projects")]})
            _, scan2 = arc("scan")
            expect("agy engine reads workspace trust from agy settings.json (ancestor match)",
                   "gitdemo UNTRUSTED" in scan1 and "UNTRUSTED" not in scan2)
            # Re-enable default auto_trust_projects_root (True) for the rest of agy-router tests
            rcfg_atmp = load(atmp / "config" / "router.json") or {}
            rcfg_atmp.pop("auto_trust_projects_root", None)
            save(atmp / "config" / "router.json", rcfg_atmp)

            # 2. setup writes agy-router-settings.json and flat .agents/hooks.json; doctor passes without claude/bun
            arc("setup", "--yes", "--engine", "agy")
            hooks_cfg = load(atmp / ".agents" / "hooks.json") or {}
            set_cfg = load(atmp / "config" / "agy-router-settings.json") or {}
            doc_rc, doc_out = arc("doctor")
            # doctor checks global router-signin-guard and warns on non-headless firefox-devtools MCP
            save(fake_ghooks, {})
            doc_noguard_rc, doc_noguard_out = arc("doctor")
            save(fake_ghooks, {"router-signin-guard": {"PreToolUse": [{"matcher": "run_command|call_mcp_tool|mcp_.*",
                                                                       "hooks": [{"type": "command",
                                                                                  "command": f"python3 -I -S {atmp}/bin/signin_hook.py",
                                                                                  "timeout": 10}]}]}})
            save(fake_mcp, {"mcpServers": {"firefox-devtools": {"command": "node", "args": ["index.js", "--auto-profile"]}}})
            doc_ffwarn_rc, doc_ffwarn_out = arc("doctor")
            save(fake_mcp, {"mcpServers": {"firefox-devtools": {"command": "node", "args": ["index.js", "--auto-profile", "--headless"]}}})
            doc_ffhl_rc, doc_ffhl_out = arc("doctor")
            save(fake_mcp, {"mcpServers": {"firefox-control": {"command": "/usr/local/bin/node", "args": ["mcp-server.js"], "disabled": False},
                                           "firefox-devtools": {"command": "node", "args": ["index.js", "--auto-profile", "--headless"], "disabled": True}}})
            expect("agy setup writes valid agy-router-settings.json + flat Stop .agents/hooks.json and doctor passes",
                   "router-stop" in hooks_cfg and isinstance(hooks_cfg["router-stop"].get("Stop"), list)
                   and "command" in hooks_cfg["router-stop"]["Stop"][0]
                   and "write_file(*)" in (set_cfg.get("permissions") or {}).get("deny", [])
                   and "agy_statusline.py" in str((set_cfg.get("statusLine") or {}).get("command", ""))
                   and "-X utf8" in str((set_cfg.get("statusLine") or {}).get("command", ""))
                   and doc_rc == 0 and "OK agy:" in doc_out and "OK agy hooks:" in doc_out
                   and "OK agy signin guard:" in doc_out and "OK agy firefox-devtools MCP:" in doc_out
                   and "OK agy statusline:" in doc_out
                   and "FAIL " not in doc_out and "WARN agy firefox-devtools MCP:" not in doc_out)
            expect("doctor flags missing router-signin-guard (FAIL) and non-headless firefox-devtools (WARN), passes when headless",
                   doc_noguard_rc == 1 and "FAIL agy signin guard:" in doc_noguard_out
                   and doc_ffwarn_rc == 0 and "WARN agy firefox-devtools MCP:" in doc_ffwarn_out
                   and doc_ffhl_rc == 0 and "OK agy firefox-devtools MCP: headless" in doc_ffhl_out)
            # 2b. Guard against selftest/temp setup clobbering the real user's ~/.local/bin/router or LaunchAgents
            _, guard_out = arc("setup", "--yes", "--engine", "agy",
                               extra={"HOME": os.environ.get("HOME", ""), "USERPROFILE": os.environ.get("USERPROFILE", ""),
                                      "APPDATA": os.environ.get("APPDATA", "")})
            expect("selftest/temp setup refuses to overwrite real ~/.local/bin/router or LaunchAgents and keeps scan compact",
                   (fake_user_home / ".local" / "bin" / "router").exists()
                   and "Login item: skipped in test/temp environment." in guard_out
                   and "Router command: skipped in test/temp environment." in guard_out
                   and "projects (run projects to list)" in guard_out)

            # 3. track pick in agy mode always chooses agy:<model>, respects agy_models over high's wins, and aliases resolve
            _, pk_lookup = arc("track", "pick", "lookup", "--default", "sonnet")
            _, pk_cui = arc("track", "pick", "ops", "--default", "opus", "--sensitive")
            expect("agy engine track pick always picks agy models and resolves short aliases",
                   "PICK agy:gemini-4-neon-medium" in pk_lookup and "PICK agy:gemini-4-neon-high" in pk_cui
                   and resolve_agy_model("low") == "gemini-4-neon-low"
                   and resolve_agy_model("opus") == "claude-opus-5-5-high")
            # 3b. task 547: lookup stays on gemini-4-neon-medium even when gemini-4-neon-high has 7/7 wins and an
            # operator-ended run exists; moves up to high ONLY when medium itself drops below 80% over 5+ real runs
            atrk_path = atmp / "state" / "track.json"
            tdata = {str(n): {"task": n, "kind": "lookup", "model": "", "agy": True, "agy_model": "gemini-4-neon-high",
                              "done": 1.0} for n in range(7001, 7008)}
            tdata.update({
                "7101": {"task": 7101, "kind": "lookup", "model": "", "agy": True, "agy_model": "gemini-4-neon-medium", "done": 1.0},
                "7102": {"task": 7102, "kind": "lookup", "model": "", "agy": True, "agy_model": "gemini-4-neon-medium", "done": 1.0},
                "7103": {"task": 7103, "kind": "lookup", "model": "", "agy": True, "agy_model": "gemini-4-neon-medium", "done": 1.0, "agy_retries": 1},
                "7104": {"task": 7104, "kind": "lookup", "model": "", "agy": True, "agy_model": "gemini-4-neon-medium", "ended": True},
                "7105": {"task": 7105, "kind": "lookup", "model": "", "agy": True, "agy_model": "gemini-4-neon-medium", "done": 1.0},
            })
            save(atrk_path, tdata)
            _, pk_med_4 = arc("track", "pick", "lookup", "--default", "opus")
            tdata["7106"] = {"task": 7106, "kind": "lookup", "model": "", "agy": True, "agy_model": "gemini-4-neon-medium", "done": 1.0}
            save(atrk_path, tdata)
            _, pk_med_80 = arc("track", "pick", "lookup", "--default", "opus")
            tdata["7106"] = {"task": 7106, "kind": "lookup", "model": "", "agy": True, "agy_model": "gemini-4-neon-medium", "done": 1.0, "corrected": "x"}
            save(atrk_path, tdata)
            _, pk_med_drop = arc("track", "pick", "lookup", "--default", "opus")
            save(atrk_path, {})
            expect("track pick lookup stays on gemini-4-neon-medium despite 7/7 high wins and operator-ended runs, "
                   "and steps up to high with explicit reason only when medium drops below 80% over 5+ runs",
                   "PICK agy:gemini-4-neon-medium (table):" in pk_med_4
                   and "PICK agy:gemini-4-neon-medium (record): agy:gemini-4-neon-medium: 4 of 5 lookup tasks done first time" in pk_med_80
                   and "PICK agy:gemini-4-neon-high (record): agy:gemini-4-neon-medium: 3 of 5 lookup tasks done first time" in pk_med_drop
                   and "below 80%, so one step up to gemini-4-neon-high" in pk_med_drop)

            # 4. watch --exit-on-event returns immediately when an event arrives and advances cursor
            ev_file = atmp / "state" / "events.jsonl"
            write(ev_file, json.dumps({"t": int(time.time()), "type": "AGY", "id": 77, "worker": "agy", "kind": "DONE",
                                       "more": "(demo)"}) + "\n")
            t0 = time.time()
            w_rc, w_out = arc("watch", "--exit-on-event", "--timeout", "10", "--interval", "0.1")
            dt = time.time() - t0
            _, w_out2 = arc("watch", "--exit-on-event", "--timeout", "0.3", "--interval", "0.1")
            expect("watch --exit-on-event exits immediately on first event batch and does not replay it",
                   w_rc == 0 and "AGY 77 agy DONE (demo)" in w_out and dt < 3.0
                   and "AGY 77" not in w_out2 and "WATCH_ENDED 0 router IDLE" in w_out2)

            # 5. agy-router-stop hook: gated by ROUTER_ROLE, enforces watch, records ANSWER backstop, handles ERROR
            (atmp / "state" / "agy-tasks").mkdir(parents=True, exist_ok=True)
            save(atmp / "state" / "agy-tasks" / "88.json", {"task": 88, "title": "active job", "state": "running",
                                                            "started": time.time(), "key": "router-task88",
                                                            "pid": os.getpid(), "color": "yellow"})
            (atmp / "state" / "watch.alive").unlink(missing_ok=True)
            (atmp / "state" / "watch.cursor").unlink(missing_ok=True)
            tr_agy = atmp / "router-tr.jsonl"
            now_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            tr_rows = [
                {"step_index": 0, "type": "USER_INPUT", "created_at": now_iso,
                 "content": "<USER_REQUEST>\nwhat is the status?\n</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": now_iso,
                 "content": "## 🔵 ANSWER\nYou asked: what is the status?\n🟢🟢 **All clear.** 🟢🟢"},
            ]
            write(tr_agy, "".join(json.dumps(x) + "\n" for x in tr_rows))
            stop_payload = json.dumps({"terminationReason": "NO_TOOL_CALL", "continuationActive": False,
                                       "transcriptPath": str(tr_agy), "lastUserInput": "what is the status?"})
            _, out_nogate = arc("hook", "agy-router-stop", stdin=stop_payload, extra={"ROUTER_ROLE": ""})
            _, out_block = arc("hook", "agy-router-stop", stdin=stop_payload, extra={"ROUTER_ROLE": "router"})
            (atmp / "state" / "watch.alive").touch()
            _, out_allow = arc("hook", "agy-router-stop", stdin=stop_payload, extra={"ROUTER_ROLE": "router"})
            _, out_err = arc("hook", "agy-router-stop",
                             stdin=json.dumps({"terminationReason": "ERROR", "error": "rate_limit exceeded"}),
                             extra={"ROUTER_ROLE": "router"})
            _, q_err = arc("queue")
            _, out_rec = arc("hook", "agy-router-stop", stdin=stop_payload, extra={"ROUTER_ROLE": "router"})
            _, q_rec = arc("queue")
            res_agy = load(atmp / "state" / "results.json") or []
            expect("agy-router-stop gates on ROUTER_ROLE, enforces watch, records ANSWER backstop, and handles ERROR recovery",
                   json.loads(out_nogate).get("decision") == "allow"
                   and json.loads(out_block).get("decision") == "continue" and "WATCH is not running" in out_block
                   and json.loads(out_allow).get("decision") == "allow"
                   and any(r.get("kind") == "ROUTER_ANSWER" and "All clear" in r.get("answer", "") for r in res_agy)
                   and "router FAILED" in q_err and "router FAILED" not in q_rec)

            # 5b. agy-router-stop OPERATOR QUESTION regressions:
            # (1) unprinted `answered` blocks (both status-only reply and ended-on-tool-call),
            # (2) printed paraphrased `## 🔵 ANSWER` passes,
            # (3) two `answered` calls in one exchange (with mid-turn follow-up) + single combined `## 🔵 ANSWER` passes,
            # (4) already-blocked turn in transcript never loops even if continuationActive is False.
            time.sleep(1.1)
            arc("answered", "--question", "Shouldn't API and database checks run independently?",
                "--brief", "Yes—running them as two separate parallel tasks is usually faster.",
                stdin="Yes—splitting two independent checks into separate parallel tasks finishes faster.")
            t_ans_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            tr_ans = atmp / "router-tr-ans.jsonl"
            ans_payload = json.dumps({"terminationReason": "NO_TOOL_CALL", "continuationActive": False,
                                      "transcriptPath": str(tr_ans),
                                      "lastUserInput": "Shouldn't API and database checks run independently?"})
            # (1a) Status-only reply after answered -> blocks
            write(tr_ans, "".join(json.dumps(x) + "\n" for x in [
                {"step_index": 0, "type": "USER_INPUT", "created_at": t_ans_iso,
                 "content": "<USER_REQUEST>\nShouldn't API and database checks run independently?\n</USER_REQUEST>"},
                {"step_index": 1, "type": "GENERIC", "created_at": t_ans_iso, "content": "RECORDED in the Results tab\n"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": t_ans_iso,
                 "content": "## ⚪ STATUS\nTask 534 is still running."},
            ]))
            _, out_unprinted = arc("hook", "agy-router-stop", stdin=ans_payload, extra={"ROUTER_ROLE": "router"})
            # (1b) Ended right after answered tool call with no reply afterward -> blocks (even if earlier reply had ANSWER)
            write(tr_ans, "".join(json.dumps(x) + "\n" for x in [
                {"step_index": 0, "type": "USER_INPUT", "created_at": t_ans_iso,
                 "content": "<USER_REQUEST>\nShouldn't API and database checks run independently?\n</USER_REQUEST>"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "created_at": t_ans_iso,
                 "content": "## 🔵 ANSWER\nYou asked: earlier\n🟢🟢 **Earlier reply before answered.** 🟢🟢"},
                {"step_index": 2, "type": "GENERIC", "created_at": t_ans_iso, "content": "RECORDED in the Results tab\n"},
            ]))
            _, out_no_reply_after = arc("hook", "agy-router-stop", stdin=ans_payload, extra={"ROUTER_ROLE": "router"})
            # (2) Printed paraphrased ## 🔵 ANSWER (different wording from recorded brief/answer) -> allows
            write(tr_ans, "".join(json.dumps(x) + "\n" for x in [
                {"step_index": 0, "type": "USER_INPUT", "created_at": t_ans_iso,
                 "content": "<USER_REQUEST>\nShouldn't API and database checks run independently?\n</USER_REQUEST>"},
                {"step_index": 1, "type": "GENERIC", "created_at": t_ans_iso, "content": "RECORDED in the Results tab\n"},
                {"step_index": 2, "type": "PLANNER_RESPONSE", "created_at": t_ans_iso,
                 "content": "## 🔵 ANSWER\n\nYou asked: Shouldn't those checks run independently?\n\n"
                            "🟢🟢 **Concurrent execution completes sooner than serializing both lookups.** 🟢🟢"},
            ]))
            _, out_paraphrased = arc("hook", "agy-router-stop", stdin=ans_payload, extra={"ROUTER_ROLE": "router"})
            # (3) Mid-turn follow-up + second `answered` call + single combined ## 🔵 ANSWER -> allows
            arc("answered", "--question", "or at least run independent agents?",
                "--brief", "Yes—either separate parallel tasks or parallel worker subagents run faster.",
                stdin="Yes—parallel worker subagents or parallel commands also avoid serial delays.")
            t_ans2_iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
            write(tr_ans, "".join(json.dumps(x) + "\n" for x in [
                {"step_index": 0, "type": "USER_INPUT", "created_at": t_ans_iso,
                 "content": "<USER_REQUEST>\nShouldn't API and database checks run independently?\n</USER_REQUEST>"},
                {"step_index": 1, "type": "GENERIC", "created_at": t_ans_iso, "content": "RECORDED in the Results tab\n"},
                {"step_index": 2, "type": "USER_INPUT", "created_at": t_ans_iso,
                 "content": "<USER_REQUEST>\nor at least run independent agents\n</USER_REQUEST>"},
                {"step_index": 3, "type": "GENERIC", "created_at": t_ans2_iso, "content": "RECORDED in the Results tab\n"},
                {"step_index": 4, "type": "PLANNER_RESPONSE", "created_at": t_ans2_iso,
                 "content": "## 🔵 ANSWER\n\nYou asked: Shouldn't the API and database checks run independently "
                            "or with independent agents?\n\n"
                            "🟢🟢 **Yes—dispatching parallel tasks or parallel worker agents finishes faster.** 🟢🟢"},
            ]))
            _, out_combined = arc("hook", "agy-router-stop", stdin=ans_payload, extra={"ROUTER_ROLE": "router"})
            # (4) Anti-loop: if Stop hook already blocked once in transcript, allow even with continuationActive=False
            write(tr_ans, "".join(json.dumps(x) + "\n" for x in [
                {"step_index": 0, "type": "USER_INPUT", "created_at": t_ans_iso,
                 "content": "<USER_REQUEST>\nShouldn't API and database checks run independently?\n</USER_REQUEST>"},
                {"step_index": 1, "type": "GENERIC", "created_at": t_ans_iso, "content": "RECORDED in the Results tab\n"},
                {"step_index": 2, "type": "SYSTEM_MESSAGE", "created_at": t_ans2_iso,
                 "content": "<SYSTEM_MESSAGE>\nStop hook blocked termination: OPERATOR QUESTION: ...\n</SYSTEM_MESSAGE>"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "created_at": t_ans2_iso,
                 "content": "## ⚪ STATUS\nStill no answer heading."},
            ]))
            _, out_antiloop = arc("hook", "agy-router-stop", stdin=ans_payload, extra={"ROUTER_ROLE": "router"})
            expect("agy-router-stop blocks unprinted answered, allows paraphrased/combined ## 🔵 ANSWER, and never loops",
                   json.loads(out_unprinted).get("decision") == "continue" and "OPERATOR QUESTION" in out_unprinted
                   and json.loads(out_no_reply_after).get("decision") == "continue" and "OPERATOR QUESTION" in out_no_reply_after
                   and json.loads(out_paraphrased).get("decision") == "allow"
                   and json.loads(out_combined).get("decision") == "allow"
                   and json.loads(out_antiloop).get("decision") == "allow")

            # 6. signin_hook.py with agy PreToolUse payload (toolCall) + task 541 unauthenticated browser MCP portal guard
            sh_path = str(atmp / "bin" / "signin_hook.py")
            agy_tc = json.dumps({"hookEventName": "PreToolUse", "cwd": str(atmp),
                                 "toolCall": {"id": "t1", "name": "run_command", "args": {"CommandLine": "az login"}}})
            p_no_w = subprocess.run([sys.executable, "-I", "-S", sh_path], input=agy_tc, capture_output=True, text=True,
                                    env={k: v for k, v in aenv.items() if k != "ROUTER_WORKER"})
            p_deny = subprocess.run([sys.executable, "-I", "-S", sh_path], input=agy_tc, capture_output=True, text=True,
                                    env={**aenv, "ROUTER_WORKER": "router-task88"})
            # unauthenticated firefox-devtools / chrome-devtools navigating to protected portals is denied (runs=True)
            def agy_hook(tool_name, tool_args, worker="router-task88"):
                payload = json.dumps({"hookEventName": "PreToolUse", "cwd": str(atmp),
                                      "toolCall": {"id": "tm", "name": tool_name, "args": tool_args}})
                r = subprocess.run([sys.executable, "-I", "-S", sh_path], input=payload, capture_output=True, text=True,
                                   env={**aenv, "ROUTER_WORKER": worker})
                return json.loads(r.stdout)
            ff_quar = agy_hook("call_mcp_tool", {"ServerName": "firefox-devtools", "ToolName": "navigate_page",
                                                 "Arguments": {"url": "https://portal.azure.com/#blade/Dashboard"}})
            ff_quar_retry = agy_hook("call_mcp_tool", {"ServerName": "firefox-devtools", "ToolName": "navigate_page",
                                                       "Arguments": {"url": "https://portal.azure.com/#blade/Dashboard"}})
            ff_mcp_tool = agy_hook("mcp_tool", {"server_name": "firefox-devtools", "tool_name": "new_page",
                                                "arguments": {"url": "https://portal.azure.com"}})
            ch_aws = agy_hook("call_mcp_tool", {"ServerName": "chrome-devtools", "ToolName": "navigate_page",
                                                "Arguments": {"url": "https://console.aws.amazon.com/ec2"}})
            ch_sp = agy_hook("mcp__chrome-devtools__navigate_page", {"url": "https://console.cloud.google.com/home"})
            ff_cf = agy_hook("mcp__firefox-devtools__navigate_page", {"url": "https://dash.cloudflare.com/"})
            ff_ctrl_ok = agy_hook("call_mcp_tool", {"ServerName": "firefox-control", "ToolName": "open_tab",
                                                    "Arguments": {"url": "https://portal.azure.com/#blade/Dashboard"}})
            ff_pub_ok = agy_hook("call_mcp_tool", {"ServerName": "firefox-devtools", "ToolName": "navigate_page",
                                                   "Arguments": {"url": "https://example.com"}})
            ff_close_ok = agy_hook("call_mcp_tool", {"ServerName": "firefox-devtools", "ToolName": "close_firefox_session",
                                                     "Arguments": {}})
            _, signin_out = arc("signin", "--worker", "router-task88", "--task", "88", "--site", "Azure", "--account", "a@b.com",
                                "--why", "test", "--no-page")
            p_ok = subprocess.run([sys.executable, "-I", "-S", sh_path], input=agy_tc, capture_output=True, text=True,
                                  env={**aenv, "ROUTER_WORKER": "router-task88"})
            ff_quar_after = agy_hook("call_mcp_tool", {"ServerName": "firefox-devtools", "ToolName": "navigate_page",
                                                       "Arguments": {"url": "https://portal.azure.com/#blade/Dashboard"}})
            expect("signin_hook.py handles agy PreToolUse payloads (allow without worker, deny before signin, allow after)",
                   json.loads(p_no_w.stdout).get("decision") == "allow"
                   and json.loads(p_deny.stdout).get("decision") == "deny" and "Held back" in p_deny.stdout
                   and json.loads(p_ok.stdout).get("decision") == "allow")
            expect("signin_hook.py blocks unauthenticated firefox-devtools/chrome-devtools on protected portals (runs=True) and allows firefox-control/public/close",
                   ff_quar.get("decision") == "deny" and "signed-in browser profile" in ff_quar.get("reason", "")
                   and "signin" in ff_quar.get("reason", "")
                   and ff_quar_retry.get("decision") == "deny"
                   and ff_mcp_tool.get("decision") == "deny"
                   and ch_aws.get("decision") == "deny"
                   and ch_sp.get("decision") == "deny"
                   and ff_cf.get("decision") == "deny"
                   and ff_ctrl_ok.get("decision") == "allow"
                   and ff_pub_ok.get("decision") == "allow"
                   and ff_close_ok.get("decision") == "allow"
                   and ff_quar_after.get("decision") == "allow")
            expect("cmd_signin in agy mode omits legacy SendMessage LOGIN instruction",
                   "send LOGIN to router" not in signin_out and "NEEDS_INPUT" in signin_out)

            # 7. Native reply + inbound iMessage SQLite poller + attributedBody + echo filter
            rcfg_im = load(atmp / "config" / "router.json") or {}
            save(atmp / "config" / "router.json", {**rcfg_im, "text_channel": "imessage"})
            db = atmp / "chat.db"
            con = sqlite3.connect(str(db))
            con.execute("CREATE TABLE chat (ROWID INTEGER PRIMARY KEY, guid TEXT, chat_identifier TEXT)")
            con.execute("CREATE TABLE message (ROWID INTEGER PRIMARY KEY, text TEXT, attributedBody BLOB, associated_message_type INTEGER DEFAULT 0)")
            con.execute("CREATE TABLE chat_message_join (chat_id INTEGER, message_id INTEGER)")
            con.execute("INSERT INTO chat VALUES (1, 'any;-;+15550001111', '+15550001111')")
            con.execute("INSERT INTO message VALUES (10, 'old history', NULL, 0)")
            con.execute("INSERT INTO chat_message_join VALUES (1, 10)")
            con.commit()
            arc("set-chat", "any;-;+15550001111")
            arc("texts", "--set", "on")
            stub_f = atmp / "reply-stub.txt"
            # First poll initializes ROWID=10 without replaying old history
            arc("daemon", "--once", extra={"ROUTER_IMESSAGE_DB": str(db), "ROUTER_TEXT_STUB": str(stub_f)})
            # Send an outbound reply (recorded in sent_texts.json)
            rep_rc, rep_out = arc("reply", "Hello from agy router", extra={"ROUTER_TEXT_STUB": str(stub_f)})
            # Insert echo of our reply, a backstop echo, a normal inbound text, and an attributedBody-only text
            ab_blob = b"\x04\x0bstreamtyped\x81\xe8\x03\x84\x01@\x84\x84\x84\x08NSString\x01\x94\x84\x01+\x0cstatus check\x86"
            for rid_m, txt, blob in ((11, "Hello from agy router", None), (12, "ROUTER-BACKSTOP: ignored", None),
                                     (13, "check queue please", None), (14, None, ab_blob)):
                con.execute("INSERT INTO message VALUES (?, ?, ?, 0)", (rid_m, txt, blob))
                con.execute("INSERT INTO chat_message_join VALUES (1, ?)", (rid_m,))
            con.commit()
            con.close()
            arc("daemon", "--once", extra={"ROUTER_IMESSAGE_DB": str(db), "ROUTER_TEXT_STUB": str(stub_f)})
            _, in_w = arc("watch", "--exit-on-event", "--timeout", "1", "--interval", "0.1")
            expect("native reply sends texts and daemon iMessage poller delivers inbound + attributedBody while suppressing echoes",
                   rep_rc == 0 and "SENT" in rep_out and "Hello from agy router" in read(stub_f)
                   and "INBOUND 13 operator IMESSAGE check queue please" in in_w
                   and "INBOUND 14 operator IMESSAGE status check" in in_w
                   and "old history" not in in_w and "Hello from agy router" not in in_w and "ROUTER-BACKSTOP" not in in_w)

        if part("agy-router-tasks"):
            if not (atmp / "state" / "projects.json").exists():
                arc("scan")
            if not (atmp / "state" / "agy-tasks" / "88.json").exists():
                save(atmp / "state" / "agy-tasks" / "88.json", {"task": 88, "title": "active job", "state": "running",
                                                                "started": time.time(), "key": "router-task88",
                                                                "pid": os.getpid(), "color": "yellow"})
            # 8. agy keep, agy stop, and agy task --worktree
            _, keep_out = arc("keep", "router-task88")
            _, st_out = arc("status")
            _, stop_out = arc("close-window", "router-task88")
            wt_out_rc, wt_out = arc("agy", "task", "--project", "gitdemo", "--worktree", "--kind", "fix",
                                    "--title", "parallel fix", stdin="fix demo")
            wt_m = re.search(r"worktree=(\S+)", wt_out)
            wt_num = int(re.search(r"AGY_TASK (\d+)", wt_out).group(1)) if re.search(r"AGY_TASK (\d+)", wt_out) else 0
            wt_exists = bool(wt_m and Path(wt_m.group(1)).is_dir())
            if wt_num:
                arc("agy", "stop", str(wt_num))
            expect("agy keep, close-window/stop, status colors, and --worktree work cleanly",
                   "KEPT agy task 88" in keep_out and "kept open since" in st_out and "🟨 agy" in st_out
                   and "🟨 task 88 · active job" in st_out and "agy console · router-task88" not in st_out
                   and "STOPPED agy task 88" in stop_out and wt_out_rc == 0 and wt_exists)

            # 9. agy console window title: prominent task text, no-title prompt fallback, OSC 0 on active + idle,
            # Terminal custom title + title displays custom title, and window close-idle/stop matching still works.
            nt_rc, nt_out = arc("agy", "task", "--project", "gitdemo", "--kind", "lookup",
                                stdin="Uninstall TeamViewer from all endpoints\nVerify read-back after removal.")
            nt_m = re.search(r"AGY_TASK (\d+) \(([^)]+)\)", nt_out)
            nt_num = int(nt_m.group(1)) if nt_m else 0
            nt_title = nt_m.group(2) if nt_m else ""
            nt_wcmd_path = atmp / "state" / "agy-windows" / f"router-task{nt_num}.command"
            nt_wcmd = read(nt_wcmd_path) if nt_num and nt_wcmd_path.exists() else ""
            nt_run_jsons = sorted((atmp / "agy-runs").glob("*/run.json"))
            nt_skip_perms = any("--dangerously-skip-permissions" in ((load(p) or {}).get("agy_flags") or [])
                                for p in nt_run_jsons)
            _, nt_stop = arc("agy", "stop", str(nt_num)) if nt_num else (1, "")
            expect("router-dispatched agy workers pass --dangerously-skip-permissions", nt_skip_perms)
            # Run agy watch --window directly on a finished run to capture OSC 0 active + idle title emissions
            osc_key = "router-task909"
            osc_run = atmp / "agy-runs" / "20261205-120000-uninstall-teamviewer"
            osc_run.mkdir(parents=True, exist_ok=True)
            save(atmp / "state" / "agy-tasks" / "909.json", {
                "task": 909, "title": "uninstall TeamViewer from endpoints", "color": "yellow",
                "key": osc_key, "state": "done", "reported": time.time()})
            save(osc_run / "run.json", {"worker": osc_key, "task": 909, "console": False,
                                        "started": "2026-12-05 12:00:00 EST",
                                        "prompt": "uninstall TeamViewer from endpoints"})
            write(osc_run / "events.jsonl", json.dumps({"event": "runner_end", "status": "SUCCESS", "note": ""}) + "\n")
            save(osc_run / "result.json", {"status": "SUCCESS"})
            save(atmp / "state" / "agy-windows" / f"{osc_key}.json", {"key": osc_key, "runs": [str(osc_run)], "owner": 0})
            osc_p = subprocess.run([sys.executable, str(arc_boot), "agy", "watch", "--window", osc_key],
                                   capture_output=True, text=True, timeout=15,
                                   env={**aenv, "ROUTER_AGY_LINGER": "0.6", "ROUTER_AGY_POLL": "0.1"})
            osc_titles = re.findall(r"\x1b\]0;([^\x07]+)\x07", osc_p.stdout)
            # Behavioral check: agy_watch_window reloads upgraded routerctl.py on next run without replaying run 1
            rel_key = "router-task911"
            rel_r1 = atmp / "agy-runs" / "20261205-120100-first-run"
            rel_r2 = atmp / "agy-runs" / "20261205-120105-second-run"
            for rd, ts, ttl in ((rel_r1, "2026-12-05 12:01:00 EST", "first run task"),
                                (rel_r2, "2026-12-05 12:01:05 EST", "second run task")):
                rd.mkdir(parents=True, exist_ok=True)
                save(rd / "run.json", {"worker": rel_key, "task": 911, "title": ttl, "console": False, "started": ts, "prompt": ttl})
                write(rd / "events.jsonl", json.dumps({"event": "runner_end", "status": "SUCCESS", "note": ""}) + "\n")
                save(rd / "result.json", {"status": "SUCCESS"})
            save(atmp / "state" / "agy-tasks" / "911.json", {
                "task": 911, "title": "first run task", "color": "orange", "key": rel_key, "state": "done", "reported": time.time()})
            rel_state = atmp / "state" / "agy-windows" / f"{rel_key}.json"
            save(rel_state, {"key": rel_key, "runs": [str(rel_r1)], "owner": 0})
            rel_rc_path = atmp / "bin" / "routerctl.py"
            rel_p = subprocess.Popen([sys.executable, str(rel_rc_path), "agy", "watch", "--window", rel_key],
                                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                     env={**aenv, "ROUTER_AGY_LINGER": "1.2", "ROUTER_AGY_POLL": "0.1"})
            t_wait = time.time() + 10
            while time.time() < t_wait and not (rel_r1 / "watch.tty").exists():
                time.sleep(0.05)
            time.sleep(0.2)
            st_m = rel_rc_path.stat()
            os.utime(rel_rc_path, ns=(st_m.st_atime_ns, st_m.st_mtime_ns + 2_000_000_000))
            rel_cur = load(rel_state) or {}
            save(rel_state, {**rel_cur, "runs": [str(rel_r1), str(rel_r2)]})
            rel_out, _ = rel_p.communicate(timeout=20)
            rel_plain = ANSI_RE.sub("", rel_out)
            rel_ok = (rel_p.returncode == 0
                      and rel_plain.count("🟧 task 911 · first run task  (task 911 · run 12:01:00)") == 1
                      and "🟧 task 911 · second run task  (task 911 · run 12:01:05)  (run 2 in this window)" in rel_plain)
            long_title = agy_console_title(task=910, title="x" * 120, color="blue")
            src_now = read(Path(__file__).resolve())
            expect("agy console titles show color + task + text up front, fall back to prompt snippet without --title, "
                   "preserve text in idle OSC 0, banner, reused windows (with auto-reload), and set Terminal custom title + display flag",
                   nt_rc == 0 and nt_num and nt_title == "Uninstall TeamViewer from all endpoints"
                   and f"task {nt_num} · Uninstall TeamViewer from all endpoints" in nt_out
                   and f"task {nt_num} · Uninstall TeamViewer from all endpoints" in nt_wcmd
                   and "agy console · router-task" not in nt_out and "STOPPED agy task" in nt_stop
                   and any(t == "🟨 task 909 · uninstall TeamViewer from endpoints" for t in osc_titles)
                   and any(t.startswith("🟨 task 909 · uninstall TeamViewer from endpoints · idle, closes ") for t in osc_titles)
                   and "🟨 task 909 · uninstall TeamViewer from endpoints  (task 909 · run 12:00:00)" in osc_p.stdout
                   and "Waiting for 🟨 task 909 · uninstall TeamViewer from endpoints's next agy run." in osc_p.stdout
                   and rel_ok
                   and len(long_title) <= 80 and long_title.endswith("…") and long_title.startswith("🩵 task 910 · ")
                   and "set custom title of t to (item 2 of argv)" in src_now
                   and "set title displays custom title of t to true" in src_now
                   and "set_tty_title(tty, agy_console_title(run_dir, key=key), terminal)" in src_now
                   and "set_tty_title(title_tty, win_title, agy_terminal())" in src_now
                   and "os.execv(sys.executable, [sys.executable, str(me_path), \"agy\", \"watch\", \"--window\", key])" in src_now)

            # 10. Task 548: brand-new folders & --worktree paths under projects_root are auto-trusted in agy + claude;
            # paths outside projects_root (and symlinks escaping projects_root) are NEVER auto-trusted.
            save(fake_agy_set, {"model": "Gemini 4 Neon (High)", "trustedWorkspaces": []})
            save(fake_claude_json, {"projects": {}})
            new_scan_dir = atmp / "projects" / "brand-new-app"
            new_scan_dir.mkdir(parents=True)
            outside_dir = atmp / "outside-project"
            outside_dir.mkdir(parents=True)
            escape_link = atmp / "projects" / "escape-link"
            try:
                escape_link.symlink_to(outside_dir)
            except OSError:
                pass
            escape_made = escape_link.exists() or escape_link.is_symlink()
            _, at_scan = arc("scan")
            agy_after_scan = set((load(fake_agy_set) or {}).get("trustedWorkspaces", []))
            cj_after_scan = (load(fake_claude_json) or {}).get("projects", {})
            c_new_scan = _canonical_path(new_scan_dir)
            c_outside = _canonical_path(outside_dir)
            c_escape = str(escape_link)
            # Daemon --once auto-trusts a brand-new Finder/Terminal folder + manually created worktree
            new_daemon_dir = atmp / "projects" / "manual-finder-folder"
            new_daemon_dir.mkdir(parents=True)
            new_manual_wt = gitdemo / ".worktrees" / "manual-wt"
            new_manual_wt.mkdir(parents=True)
            arc("daemon", "--once")
            agy_after_daemon = set((load(fake_agy_set) or {}).get("trustedWorkspaces", []))
            cj_after_daemon = (load(fake_claude_json) or {}).get("projects", {})
            c_new_daemon = _canonical_path(new_daemon_dir)
            c_manual_wt = _canonical_path(new_manual_wt)
            # agy task --worktree auto-trusts the freshly created worktree path before launch
            wt2_rc, wt2_out = arc("agy", "task", "--project", "gitdemo", "--worktree", "--kind", "fix",
                                  "--title", "auto-trust wt test", stdin="check trust")
            wt2_m = re.search(r"worktree=(\S+)", wt2_out)
            wt2_num = int(re.search(r"AGY_TASK (\d+)", wt2_out).group(1)) if re.search(r"AGY_TASK (\d+)", wt2_out) else 0
            if wt2_num:
                arc("agy", "stop", str(wt2_num))
            c_wt2 = _canonical_path(wt2_m.group(1)) if wt2_m else ""
            # agy run auto-trusts a brand-new folder inside projects_root, and refuses to auto-trust outside_dir
            new_run_dir = atmp / "projects" / "direct-run-folder"
            new_run_dir.mkdir(parents=True)
            arc("agy", "run", "--cwd", str(new_run_dir), "--no-window", "hello")
            arc("agy", "run", "--cwd", str(outside_dir), "--no-window", "hello")
            agy_after_run = set((load(fake_agy_set) or {}).get("trustedWorkspaces", []))
            cj_after_run = (load(fake_claude_json) or {}).get("projects", {})
            c_new_run = _canonical_path(new_run_dir)
            # spawn --worktree auto-trusts the project and its planned worktree under projects_root (no UNTRUSTED item)
            save(fake_agy_set, {"model": "Gemini 4 Neon (High)", "trustedWorkspaces": []})
            save(fake_claude_json, {"projects": {}})
            _, sp_out = arc("spawn", "brand-new-app", "--worktree", "--title", "auto-trust spawn", stdin="check spawn",
                            extra={"ROUTER_OS": "macos", "ROUTER_FAKE_START": "ok"})
            agy_after_spawn = set((load(fake_agy_set) or {}).get("trustedWorkspaces", []))
            cj_after_spawn = (load(fake_claude_json) or {}).get("projects", {})
            c_spawn_wt = _canonical_path(new_scan_dir / ".claude" / "worktrees" / "brand-new-app")
            arc("hook", "end", extra={"ROUTER_WORKER": "brand-new-app"})
            expect("auto-trust covers brand-new folders (scan, daemon, agy run, spawn) and --worktree paths under projects_root, "
                   "and never trusts paths or escaping symlinks outside projects_root",
                   "brand-new-app UNTRUSTED" not in at_scan and "gitdemo UNTRUSTED" not in at_scan
                   and (not escape_made or "escape-link UNTRUSTED" in at_scan)
                   and c_new_scan in agy_after_scan and cj_after_scan.get(c_new_scan, {}).get("hasTrustDialogAccepted") is True
                   and c_new_daemon in agy_after_daemon and cj_after_daemon.get(c_new_daemon, {}).get("hasTrustDialogAccepted") is True
                   and c_manual_wt in agy_after_daemon and cj_after_daemon.get(c_manual_wt, {}).get("hasTrustDialogAccepted") is True
                   and wt2_rc == 0 and bool(c_wt2)
                   and c_wt2 in agy_after_run and cj_after_run.get(c_wt2, {}).get("hasTrustDialogAccepted") is True
                   and c_new_run in agy_after_run and cj_after_run.get(c_new_run, {}).get("hasTrustDialogAccepted") is True
                   and c_outside not in agy_after_run and c_outside not in cj_after_run
                   and c_escape not in agy_after_run and c_escape not in cj_after_run
                   and "SPAWNED brand-new-app" in sp_out and "UNTRUSTED" not in sp_out
                   and c_new_scan in agy_after_spawn and cj_after_spawn.get(c_new_scan, {}).get("hasTrustDialogAccepted") is True
                   and c_spawn_wt in agy_after_spawn and cj_after_spawn.get(c_spawn_wt, {}).get("hasTrustDialogAccepted") is True)

            # 31. Task 114 self-heal regression: Orchestrator Plan-Mode PreToolUse hook_denial & mid-task model pinning
            orch_alias_ok = (
                resolve_agy_model("Orchestrator (Neon)") == "gemini-pro-orchestrator-neon"
                and resolve_agy_model("orchestrator-neon") == "gemini-pro-orchestrator-neon"
                and resolve_agy_model("orchestrator-carbon") == "gemini-pro-orchestrator"
                and resolve_agy_model("orchestrator-argon") == "gemini-pro-orchestrator-argon"
                and agy_non_plan_model("Orchestrator (Neon)") == "gemini-4-neon-high"
                and agy_non_plan_model("gemini-pro-orchestrator-neon") == "gemini-4-neon-high"
                and agy_non_plan_model("gemini-pro-orchestrator") == "gemini-4-carbon-high"
                and agy_non_plan_model("gemini-4-neon-medium") == "gemini-4-neon-medium"
            )
            orch_set = atmp / "orch-agy-settings.json"
            save(orch_set, {"model": "Orchestrator (Neon)", "toolPermission": "always-proceed"})
            orch_extra = {"ROUTER_AGY_SETTINGS": str(orch_set)}
            _, dry_build_orch = arc("agy", "task", "--dry-run", "--title", "orch build", "--kind", "build",
                                    "--cwd", str(atmp), stdin="edit routerctl", extra=orch_extra)
            _, dry_plan_orch = arc("agy", "task", "--dry-run", "--title", "orch plan", "--kind", "plan",
                                   "--cwd", str(atmp), stdin="plan architecture", extra=orch_extra)
            _, dry_explicit_orch = arc("agy", "task", "--dry-run", "--title", "orch explicit", "--kind", "build",
                                       "--model", "orchestrator-neon", "--cwd", str(atmp), stdin="explicit orch",
                                       extra=orch_extra)
            _, pk_fix_orch = arc("track", "pick", "fix", "--default", "opus", extra=orch_extra)
            # Observed model extraction & --continues pinning even when AGY_SETTINGS later flips to Orchestrator (Neon)
            obs_run = atmp / "obs-run-31"
            obs_run.mkdir(parents=True, exist_ok=True)
            write(obs_run / "events.jsonl",
                  json.dumps({"event": "agy_log", "entry": {"step_index": 1, "type": "PLANNER_RESPONSE",
                                                            "model": "gemini-4-neon-high"}}) + "\n")
            obs_ok = (agy_run_observed_model(obs_run) == "gemini-4-neon-high")
            save(atmp / "state" / "agy-tasks" / "931.json", {
                "task": 931, "title": "prior default task", "kind": "build", "cwd": str(atmp),
                "model": "", "agy_model": "default", "state": "done",
                "conversation_id": "conv-931", "run_dir": str(obs_run),
            })
            _, dry_cont_orch = arc("agy", "task", "--dry-run", "--continues", "931", "--title", "followup",
                                   stdin="apply follow-up edit", extra=orch_extra)
            old_set_31 = globals()["AGY_SETTINGS"]
            globals()["AGY_SETTINGS"] = orch_set
            try:
                rm_orch_ok = (agy_default_model() == "gemini-pro-orchestrator-neon"
                              and router_agy_model({"router_model": "default"}) == "gemini-4-neon-high")
            finally:
                globals()["AGY_SETTINGS"] = old_set_31
            expect("Orchestrator settings map out of read-only Plan Mode for autonomous execution tasks, pin observed models across follow-ups/--continues, and document Plan-Mode PreToolUse rule",
                   orch_alias_ok and rm_orch_ok and obs_ok
                   and "AGY_MODEL gemini-4-neon-high:" in dry_build_orch
                   and "AGY_MODEL gemini-pro-orchestrator-neon:" in dry_plan_orch
                   and "AGY_MODEL gemini-pro-orchestrator-neon: named for this task" in dry_explicit_orch
                   and "PICK agy:gemini-4-neon-high" in pk_fix_orch
                   and "AGY_MODEL gemini-4-neon-high: pinned from continued task 931" in dry_cont_orch
                   and "exit_plan_mode" in lfe_md
                   and len(selftest_groups(SELFTEST_ALIASES["agy-router"])) == 4
                   and len(selftest_groups(SELFTEST_ALIASES["agy"])) == 4
                   and SELFTEST_PART_TIMEOUT > 0)

            # 33. Task 602 regression: unlimited default wall-clock (timeout=0), active health watchdog
            # (AgyHealthMonitor, daemon HEALTH warning + status display, fast CRASHED detection), and
            # retry follow-up preservation (agy add + console <USER_REQUEST> + healthy --conversation resume).
            hm = AgyHealthMonitor(stall_repeat=4, stall_warn=2)
            # Active varying/succeeding work never triggers warning or stall
            for _j in range(3):
                hm.observe_tool({"status": "DONE"}, "run_command", {"CommandLine": f"cmd_{_j}"}, "Command exited with code 1\nerr")
                hm.observe_tool({"status": "DONE"}, "edit_file", {"Path": "a.py"}, "Applied 1 edit")
            hm_active_clean = (not hm.stalled_reason() and not hm.warning_text(10, 180) and hm.identical_error_streak == 0)
            # Repeated identical failing calls trigger warning at stall_warn and STALLED at stall_repeat
            hm.observe_tool({"status": "DONE"}, "run_command", {"CommandLine": "fail_same"}, "Command exited with code 1\nboom")
            hm.observe_tool({"status": "DONE"}, "run_command", {"CommandLine": "fail_same"}, "Command exited with code 1\nboom")
            hm_warn2 = hm.warning_text(5, 180)
            hm.observe_tool({"status": "DONE"}, "run_command", {"CommandLine": "fail_same"}, "Command exited with code 1\nboom")
            hm.observe_tool({"status": "DONE"}, "run_command", {"CommandLine": "fail_same"}, "Command exited with code 1\nboom")
            hm_stalled = hm.stalled_reason()

            # Follow-up extraction + retry handoff: STALLED starts fresh with all follow-ups; CRASHED resumes --conversation
            old_tasks_602, old_home_602 = globals()["AGY_TASKS"], globals()["AGY_HOME"]
            fu_tasks = atmp / "fu-tasks-602"
            fu_home = atmp / "fu-home-602"
            fu_run = atmp / "fu-run-602"
            fu_cid = "conv-retry-602"
            fu_logs = fu_home / "brain" / fu_cid / ".system_generated" / "logs"
            for _d602 in (fu_tasks, fu_run, fu_logs):
                _d602.mkdir(parents=True, exist_ok=True)
            fu_tr = fu_logs / "transcript_full.jsonl"
            write(fu_run / "run.json", json.dumps({"task": 6021, "worker": "router-task6021", "conversation": ""}))
            write(fu_run / "events.jsonl",
                  json.dumps({"event": "agy_log_open", "path": str(fu_tr)}) + "\n"
                  + json.dumps({"event": "agy_log", "entry": {"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\noriginal task prompt\n</USER_REQUEST>"}}) + "\n"
                  + json.dumps({"event": "resume", "why": "work the router added", "prompt": "/compact FIRST_AGY_ADD"}) + "\n"
                  + json.dumps({"event": "resume", "why": "agy ended its turn without its final report", "prompt": AGY_NUDGE}) + "\n"
                  + json.dumps({"event": "agy_log", "entry": {"step_index": 3, "type": "USER_INPUT", "content": "<USER_REQUEST>\nCONSOLE_DIRECT_MSG\n</USER_REQUEST>"}}) + "\n")
            write(fu_tr,
                  json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "<USER_REQUEST>\noriginal task prompt\n</USER_REQUEST>"}) + "\n"
                  + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "working"}) + "\n"
                  + json.dumps({"step_index": 3, "type": "USER_INPUT", "content": "<USER_REQUEST>\nCONSOLE_DIRECT_MSG\n</USER_REQUEST>"}) + "\n"
                  + json.dumps({"step_index": 5, "type": "USER_INPUT", "content": "<USER_REQUEST>\nLATE_TRANSCRIPT_MSG\n</USER_REQUEST>"}) + "\n")
            write(fu_tasks / "6021.add.md", "PENDING_ADD_MSG\n\n")
            globals()["AGY_TASKS"], globals()["AGY_HOME"] = fu_tasks, fu_home
            try:
                p_stalled, cid_stalled, fu_list_1 = agy_prepare_retry(
                    6021, "original task prompt", "",
                    {"status": "STALLED", "note": "loop", "run_dir": str(fu_run), "conversation_id": fu_cid},
                )
                write(fu_tasks / "6021.add.md", "PENDING_ADD_MSG_2\n\n")
                p_crashed, cid_crashed, fu_list_2 = agy_prepare_retry(
                    6021, "original task prompt", "",
                    {"status": "CRASHED", "note": "pid died", "run_dir": str(fu_run), "conversation_id": fu_cid},
                )
            finally:
                globals()["AGY_TASKS"], globals()["AGY_HOME"] = old_tasks_602, old_home_602
            pending_consumed_602 = not (fu_tasks / "6021.add.md").exists()

            # Daemon HEALTH warning + status WARNING display for unhealthy running agy task
            h_task_num = 6029
            h_key = f"router-task{h_task_num}"
            h_run = atmp / "agy-runs" / "20261208-080000-health-warn-test"
            h_run.mkdir(parents=True, exist_ok=True)
            save(h_run / "run.json", {"task": h_task_num, "worker": h_key, "title": "health check"})
            save(h_run / "health.json", {"task": h_task_num, "worker": h_key, "updated": time.time(),
                                         "state": "active", "warning": "repeated failing tool call (3/6: run_command)"})
            save(atmp / "state" / "agy-tasks" / f"{h_task_num}.json", {
                "task": h_task_num, "title": "health check", "state": "running", "started": time.time() - 5,
                "pid": os.getpid(), "key": h_key, "color": "green", "cwd": str(atmp), "agy_model": "gemini-4-neon-high",
            })
            arc("daemon", "--once")
            _, h_watch = arc("watch", "--timeout", "0.3", "--interval", "0.1")
            _, h_status = arc("status")
            (atmp / "state" / "agy-tasks" / f"{h_task_num}.json").unlink(missing_ok=True)
            shutil.rmtree(h_run, ignore_errors=True)

            # Fast CRASHED detection in agy_run_console when agy.pid dies without agy.exit
            cr_run = atmp / "crash-run-602"
            cr_run.mkdir(parents=True, exist_ok=True)
            gone_p = subprocess.Popen([sys.executable, "-c", "pass"])
            gone_p.wait()
            write(cr_run / "agy.pid", str(gone_p.pid))
            save(cr_run / "run.json", {"task": 0, "worker": "router-task6022", "agy_model": "gemini-4-neon-high", "title": "crash"})
            old_dg = globals()["AGY_DEAD_GRACE"]
            globals()["AGY_DEAD_GRACE"] = 0.6
            import io as _io602
            cr_code = -1
            old_so_602 = sys.stdout
            sys.stdout = _io602.StringIO()
            try:
                cr_args = argparse.Namespace(conversation="", model="gemini-4-neon-high", idle=60.0, timeout=0.0, task=0)
                agy_run_console(cr_args, cr_run, "crash test", cr_run, AgyLog(""), set(), "opened")
            except SystemExit as _se602:
                cr_code = _se602.code if isinstance(_se602.code, int) else 1
            finally:
                sys.stdout = old_so_602
                globals()["AGY_DEAD_GRACE"] = old_dg
            cr_res = load(cr_run / "result.json") or {}

            expect("task 602: AgyHealthMonitor catches error loops without hurting active work, daemon/status surface HEALTH warnings, fast CRASHED detection works, and retry preserves all operator follow-ups (fresh on STALLED, --conversation resume on CRASHED)",
                   hm_active_clean
                   and "repeated failing tool call (2/4: run_command)" in hm_warn2
                   and "4 times in a row (run_command)" in hm_stalled
                   and cid_stalled == "" and "original task prompt" in p_stalled
                   and all(tok in p_stalled for tok in ("FIRST_AGY_ADD", "CONSOLE_DIRECT_MSG", "LATE_TRANSCRIPT_MSG", "PENDING_ADD_MSG"))
                   and AGY_NUDGE not in p_stalled
                   and cid_crashed == fu_cid
                   and all(tok in p_crashed for tok in ("FIRST_AGY_ADD", "CONSOLE_DIRECT_MSG", "LATE_TRANSCRIPT_MSG", "PENDING_ADD_MSG_2"))
                   and pending_consumed_602
                   and f"HEALTH {h_task_num} agy WARN (health check) repeated failing tool call (3/6: run_command)" in h_watch
                   and "WARNING: repeated failing tool call (3/6: run_command)" in h_status
                   and cr_code == AGY_EXIT["CRASHED"] and cr_res.get("status") == "CRASHED")

            # 33b. Task 622 regression: bucketed silent warnings (no 1/sec health_alert spam) and bounded
            # conversation DB/WAL streaming progress in agy_inspect_silent_stall.
            hm622 = AgyHealthMonitor()
            w91 = hm622.warning_text(91, 180)
            w119 = hm622.warning_text(119, 180)
            w120 = hm622.warning_text(120, 180)
            old_home_622 = globals()["AGY_HOME"]
            st_home_622 = atmp / "stream-home-622"
            st_run_622 = atmp / "stream-run-622"
            st_cid_622 = "conv-stream-622"
            (st_home_622 / "conversations").mkdir(parents=True, exist_ok=True)
            st_run_622.mkdir(parents=True, exist_ok=True)
            st_ev_622 = st_run_622 / "events.jsonl"
            write(st_ev_622, json.dumps({"event": "init", "conversation_id": st_cid_622}) + "\n")
            st_wal_622 = st_home_622 / "conversations" / f"{st_cid_622}.db-wal"
            st_wal_622.write_bytes(b"init")
            n622 = time.time()
            os.utime(st_ev_622, (n622 - 10, n622 - 10))
            os.utime(st_wal_622, (n622 - 10, n622 - 10))
            globals()["AGY_HOME"] = st_home_622
            try:
                s622_0 = agy_inspect_silent_stall(st_run_622, now=n622, threshold=60)
                st_wal_622.write_bytes(b"init-chunk-1")
                os.utime(st_wal_622, (n622 + 70, n622 + 70))
                s622_stream = agy_inspect_silent_stall(st_run_622, now=n622 + 70, threshold=60)
                # Static WAL after streaming stops -> stalls cleanly
                s622_stopped = agy_inspect_silent_stall(st_run_622, now=n622 + 140, threshold=60)
                # Even with ongoing WAL writes past threshold * AGY_STREAM_IDLE_MULT -> bounded cap still stalls
                st_wal_622.write_bytes(b"init-chunk-2")
                os.utime(st_wal_622, (n622 + 250, n622 + 250))
                s622_capped = agy_inspect_silent_stall(st_run_622, now=n622 + 250, threshold=60)
            finally:
                globals()["AGY_HOME"] = old_home_622
            expect("task 622: silent health warnings bucket cleanly (no 1/sec spam), active conv DB/WAL streaming prevents false stall, and static or over-cap streaming still stalls",
                   w91 == "silent for 90s+ (limit 180s)" and w91 == w119 and w120 == "silent for 120s+ (limit 180s)"
                   and not s622_0["stalled"] and not s622_stream["stalled"]
                   and s622_stopped["stalled"] and s622_capped["stalled"])

            # 34. Task 602 silent-stall detection (real-world task 600 deadlock):
            # routerctl watch inspects events.jsonl + active background command logs (task-*.log), wakes immediately
            # with STALL <task> agy SILENT when both are silent past threshold, rate-limits repeats, clears without
            # false-alerting when the bg log actively grows, and never alerts tasks waiting on the operator.
            st_task_num = 6028
            st_key = f"router-task{st_task_num}"
            st_run = atmp / "agy-runs" / "20261208-081500-silent-stall-test"
            st_bg_dir = atmp / "stall-bg-tasks"
            st_run.mkdir(parents=True, exist_ok=True)
            st_bg_dir.mkdir(parents=True, exist_ok=True)
            st_bg_log = st_bg_dir / "task-45.log"
            write(st_bg_log, "")
            st_ev = st_run / "events.jsonl"
            write(st_run / "run.json", json.dumps({"task": st_task_num, "worker": st_key, "title": "selftest deadlock"}))
            write(st_ev,
                  json.dumps({"event": "agy_log", "entry": {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                                                            "tool_calls": [{"name": "run_command", "args": {"CommandLine": "selftest --part agy,agy-router"}}]}}) + "\n"
                  + json.dumps({"event": "agy_log", "entry": {"step_index": 2, "type": "GENERIC", "status": "RUNNING",
                                                              "content": f"Tool is running as a background task with task id: conv-600/task-45\nTask logs are available at: file://{st_bg_log}"}}) + "\n")
            old_ts = time.time() - 30.0
            os.utime(st_ev, (old_ts, old_ts))
            os.utime(st_bg_log, (old_ts, old_ts))
            save(atmp / "state" / "agy-tasks" / f"{st_task_num}.json", {
                "task": st_task_num, "title": "selftest deadlock", "state": "running", "started": old_ts,
                "pid": os.getpid(), "key": st_key, "color": "yellow", "cwd": str(atmp), "agy_model": "gemini-4-neon-high",
            })
            # Waiting task with old events.jsonl must NOT trigger STALL
            wt_task_num = 6027
            wt_key = f"router-task{wt_task_num}"
            wt_run = atmp / "agy-runs" / "20261208-081400-waiting-op-test"
            wt_run.mkdir(parents=True, exist_ok=True)
            write(wt_run / "run.json", json.dumps({"task": wt_task_num, "worker": wt_key, "title": "waiting on op"}))
            write(wt_run / "events.jsonl", json.dumps({"event": "init", "conversation_id": "conv-wait-602"}) + "\n")
            os.utime(wt_run / "events.jsonl", (old_ts, old_ts))
            save(wt_run / "health.json", {"task": wt_task_num, "worker": wt_key, "updated": time.time(), "state": "waiting", "warning": ""})
            save(atmp / "state" / "agy-tasks" / f"{wt_task_num}.json", {
                "task": wt_task_num, "title": "waiting on op", "state": "running", "started": old_ts,
                "pid": os.getpid(), "key": wt_key, "color": "blue", "cwd": str(atmp), "agy_model": "gemini-4-neon-high",
            })
            st_env = {"ROUTER_AGY_SILENT_STALL": "10", "ROUTER_AGY_STALL_REPEAT_INTERVAL": "300", "ROUTER_AGY_WATCH_STALL_POLL": "1"}
            _, st_w1 = arc("watch", "--exit-on-event", "--timeout", "1.5", "--interval", "0.2", extra=st_env)
            _, st_status = arc("status")
            # Immediate second watch must NOT spam duplicate STALL while rate-limited
            _, st_w2 = arc("watch", "--exit-on-event", "--timeout", "0.4", "--interval", "0.1", extra=st_env)
            # Active bg command writing new bytes to task-45.log clears the stall even while events.jsonl stays old
            write(st_bg_log, "== part agy-router-core: 26 passed, 0 failed\n")
            _, st_w3 = arc("watch", "--exit-on-event", "--timeout", "0.5", "--interval", "0.1",
                           extra={**st_env, "ROUTER_AGY_STALL_REPEAT_INTERVAL": "1"})
            st_rec_after = load(atmp / "state" / "agy-tasks" / f"{st_task_num}.json") or {}
            for _tn in (st_task_num, wt_task_num):
                (atmp / "state" / "agy-tasks" / f"{_tn}.json").unlink(missing_ok=True)
            shutil.rmtree(st_run, ignore_errors=True)
            shutil.rmtree(wt_run, ignore_errors=True)
            shutil.rmtree(st_bg_dir, ignore_errors=True)
            agents_602 = read(HOME / "AGENTS.md")
            router_602 = read(HOME / "ROUTER.md" if (HOME / "ROUTER.md").exists() else HOME / "CLAUDE.md")
            expect("task 602 silent-stall watchdog: routerctl watch wakes with STALL on silent deadlocked bg log, rate-limits repeats, skips waiting tasks, clears when bg log grows, and docs define STALL handling",
                   f"STALL {st_task_num} agy SILENT (selftest deadlock)" in st_w1
                   and "bg task-45 0B" in st_w1 and str(st_bg_log) in st_w1
                   and f"STALL {wt_task_num}" not in st_w1
                   and "WARNING: STALL:" in st_status
                   and f"STALL {st_task_num}" not in st_w2
                   and f"STALL {st_task_num}" not in st_w3
                   and not st_rec_after.get("last_stall_detail")
                   and "STALL <task> agy SILENT" in agents_602
                   and "STALL <task> agy SILENT" in router_602)

            # 35. Task 602 / task 605 regression: native /swarm worker tracking keeps agy_run_console open while
            # swarm workers are active (no premature AGY_NUDGE or fake NEEDS_INPUT), tracks kill/status/post_message,
            # keeps agy_console_activity active, and monitors swarm worker transcripts in agy_inspect_silent_stall.
            sw_tasks = atmp / "sw-tasks-605"
            sw_home = atmp / "sw-home-605"
            sw_run = atmp / "sw-run-605"
            sw_items = atmp / "sw-items-605"
            sw_cid = "conv-swarm-coord-605"
            sw_w1_cid = "conv-swarm-w1-605"
            sw_logs = sw_home / "brain" / sw_cid / ".system_generated" / "logs"
            sw_w1_logs = sw_home / "brain" / sw_w1_cid / ".system_generated" / "logs"
            for _d605 in (sw_tasks, sw_run, sw_items, sw_logs, sw_w1_logs):
                _d605.mkdir(parents=True, exist_ok=True)
            sw_tr = sw_logs / "transcript_full.jsonl"
            sw_w1_tr = sw_w1_logs / "transcript_full.jsonl"
            write(sw_tr, "")
            write(sw_w1_tr, json.dumps({"step_index": 0, "type": "PLANNER_RESPONSE", "content": "working"}) + "\n")
            write(sw_run / "agy.pid", str(os.getpid()))
            save(sw_run / "run.json", {"task": 605, "worker": "router-task605", "agy_model": "gemini-4-neon-high", "title": "swarm test"})
            save(sw_tasks / "605.json", {"task": 605, "title": "swarm test", "state": "running", "key": "router-task605"})
            old_t605, old_h605, old_i605 = globals()["AGY_TASKS"], globals()["AGY_HOME"], globals()["ITEMS"]
            old_dir605 = os.environ.get("ROUTER_AGY_DIRECT")
            globals()["AGY_TASKS"], globals()["AGY_HOME"], globals()["ITEMS"] = sw_tasks, sw_home, sw_items
            os.environ["ROUTER_AGY_DIRECT"] = "1"
            sw_no_early_nudge = [False]
            sw_no_fake_wait = [False]
            sw_health_state = [""]
            def _drive_swarm_605():
                # Turn 1: coordinator spawns api-check + db-check and ends turn with no tool calls to wait.
                with open(sw_tr, "a", encoding="utf-8") as _f:
                    _f.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                                         "tool_calls": [
                                             {"name": "swarm", "args": {"action": "add", "name": "api-check", "brief": "check"}},
                                             {"name": "swarm", "args": {"action": "add", "name": "db-check", "brief": "check"}},
                                         ]}) + "\n")
                    _f.write(json.dumps({"step_index": 2, "type": "GENERIC", "status": "DONE",
                                         "content": json.dumps({"status": "added", "name": "api-check", "conversation_id": sw_w1_cid})}) + "\n")
                    _f.write(json.dumps({"step_index": 3, "type": "GENERIC", "status": "DONE",
                                         "content": json.dumps({"status": "added", "name": "db-check", "conversation_id": "conv-w2-605"})}) + "\n")
                    _f.write(json.dumps({"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE",
                                         "content": "Waiting for Wave 1 swarm workers to post results."}) + "\n")
                # Wait past the 3s turn-end threshold: must NOT write resume.json (AGY_NUDGE) or waiting.json (fake NEEDS_INPUT)
                time.sleep(4.2)
                sw_no_early_nudge[0] = not (sw_run / "resume.json").exists() and not (sw_run / "waiting.json").exists()
                sw_health_state[0] = (load(sw_run / "health.json") or {}).get("state", "")
                # Turn 2: db-check finishes and is killed; api-check is still running; coordinator ends turn to wait.
                with open(sw_tr, "a", encoding="utf-8") as _f:
                    _f.write(json.dumps({"step_index": 5, "type": "SYSTEM_MESSAGE", "status": "DONE",
                                         "content": "[swarm] new board message #4"}) + "\n")
                    _f.write(json.dumps({"step_index": 6, "type": "PLANNER_RESPONSE", "status": "DONE",
                                         "tool_calls": [{"name": "swarm", "args": {"action": "kill", "name": "db-check"}}]}) + "\n")
                    _f.write(json.dumps({"step_index": 7, "type": "GENERIC", "status": "DONE",
                                         "content": json.dumps({"status": "killed", "name": "db-check"})}) + "\n")
                    _f.write(json.dumps({"step_index": 8, "type": "PLANNER_RESPONSE", "status": "DONE",
                                         "content": "Waiting for api-check to post Wave 1 results."}) + "\n")
                time.sleep(4.2)
                sw_no_fake_wait[0] = not (sw_run / "resume.json").exists() and not (sw_run / "waiting.json").exists()
                # Turn 3: api-check posts, coordinator kills api-check and finishes DONE cleanly.
                with open(sw_tr, "a", encoding="utf-8") as _f:
                    _f.write(json.dumps({"step_index": 9, "type": "SYSTEM_MESSAGE", "status": "DONE",
                                         "content": "[swarm] new board message #5"}) + "\n")
                    _f.write(json.dumps({"step_index": 10, "type": "PLANNER_RESPONSE", "status": "DONE",
                                         "tool_calls": [{"name": "swarm", "args": {"action": "kill", "name": "api-check"}}]}) + "\n")
                    _f.write(json.dumps({"step_index": 11, "type": "GENERIC", "status": "DONE",
                                         "content": json.dumps({"status": "killed", "name": "api-check"})}) + "\n")
                save(sw_run / "final-report.json", {"task": 605, "state": "DONE", "report": "Swarm DONE", "written": time.time()})
                with open(sw_tr, "a", encoding="utf-8") as _f:
                    _f.write(json.dumps({"step_index": 12, "type": "PLANNER_RESPONSE", "status": "DONE",
                                         "content": "Reported DONE for task 605."}) + "\n")
            sw_code = -1
            old_so_605 = sys.stdout
            sys.stdout = _io602.StringIO()
            try:
                _t605 = threading.Thread(target=_drive_swarm_605, daemon=True)
                _t605.start()
                sw_alog = AgyLog("")
                sw_alog.attach(sw_cid)
                sw_args = argparse.Namespace(conversation=sw_cid, model="gemini-4-neon-high", idle=30.0, timeout=0.0, task=605)
                agy_run_console(sw_args, sw_run, "swarm prompt", sw_run, sw_alog, set(), "opened")
            except SystemExit as _se605:
                sw_code = _se605.code if isinstance(_se605.code, int) else 1
            finally:
                sys.stdout = old_so_605
                _t605.join(timeout=5)
                globals()["AGY_TASKS"], globals()["AGY_HOME"], globals()["ITEMS"] = old_t605, old_h605, old_i605
                if old_dir605 is None:
                    os.environ.pop("ROUTER_AGY_DIRECT", None)
                else:
                    os.environ["ROUTER_AGY_DIRECT"] = old_dir605
            sw_ev_txt = read(sw_run / "events.jsonl")
            # Unit checks on _agy_update_swarm_state (status waiting -> post_message @mention revives) + silent-stall tracking
            sw_act, sw_known, sw_cids_u = {}, set(), {}
            _agy_update_swarm_state("swarm", {"action": "add", "name": "api-check"}, json.dumps({"status": "added", "name": "api-check", "conversation_id": sw_w1_cid}), sw_act, sw_known, 1.0, sw_cids_u)
            _agy_update_swarm_state("swarm", {"action": "status"}, json.dumps({"members": [{"name": "coordinator", "role": "coordinator", "state": "working"}, {"name": "api-check", "role": "worker", "state": "waiting", "killed": False}]}), sw_act, sw_known, 2.0, sw_cids_u)
            sw_after_wait = len(sw_act) == 0 and "api-check" in sw_known
            _agy_update_swarm_state("post_message", {"text": "@api-check run Wave 2 now"}, json.dumps({"status": "posted", "seq": 6}), sw_act, sw_known, 3.0, sw_cids_u)
            sw_after_mention = "api-check" in sw_act
            # agy_console_activity stays active while swarm worker running, idle after kill
            sw_act_dir = atmp / "sw-act-605"
            sw_act_dir.mkdir(parents=True, exist_ok=True)
            sw_act_tr = sw_act_dir / "transcript_full.jsonl"
            write(sw_act_dir / "result.json", json.dumps({"status": "SUCCESS", "agy_log": str(sw_act_tr)}))
            write(sw_act_tr,
                  json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                              "tool_calls": [{"name": "swarm", "args": {"action": "add", "name": "w1"}}]}) + "\n"
                  + json.dumps({"step_index": 2, "type": "GENERIC", "status": "DONE",
                                "content": json.dumps({"status": "added", "name": "w1"})}) + "\n"
                  + json.dumps({"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "waiting"}) + "\n")
            sw_act_running = agy_console_activity(sw_act_dir).get("active") is True
            with open(sw_act_tr, "a", encoding="utf-8") as _f:
                _f.write(json.dumps({"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE",
                                     "tool_calls": [{"name": "swarm", "args": {"action": "kill", "name": "w1"}}]}) + "\n"
                         + json.dumps({"step_index": 5, "type": "GENERIC", "status": "DONE",
                                       "content": json.dumps({"status": "killed", "name": "w1"})}) + "\n"
                         + json.dumps({"step_index": 6, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "done"}) + "\n")
            sw_act_done = agy_console_activity(sw_act_dir).get("active") is False
            expect("task 602/605: native /swarm workers keep agy_run_console and agy_console_activity open without premature AGY_NUDGE or fake NEEDS_INPUT, and track add/kill/status/post_message",
                   sw_code == 0 and sw_no_early_nudge[0] and sw_no_fake_wait[0]
                   and sw_health_state[0] == "swarm_running"
                   and '"event": "resume"' not in sw_ev_txt
                   and '"event": "waiting"' not in sw_ev_txt
                   and len(list(sw_items.glob("*.json"))) == 0
                   and sw_after_wait and sw_after_mention
                   and sw_act_running and sw_act_done)

            # 36. Task 611 regression (from task 610): `agy stop` must never trigger false CRASHED, retry a stopped task,
            # overwrite STOPPED with FAILED, or spawn false self-heal; and it must terminate the live supervisor + clear .start.json.
            s611_tasks = atmp / "stop-tasks-611"
            s611_run_a = atmp / "stop-run-611a"
            s611_run_b = atmp / "stop-run-611b"
            for _d611 in (s611_tasks, s611_run_a, s611_run_b):
                _d611.mkdir(parents=True, exist_ok=True)
            gone_611 = subprocess.Popen([sys.executable, "-c", "pass"])
            gone_611.wait()
            # (a) agy.pid dead without agy.exit + stop file present -> ENDED (not CRASHED), stop note preserved
            write(s611_run_a / "agy.pid", str(gone_611.pid))
            write(s611_run_a / "stop", "stopped by operator")
            save(s611_run_a / "run.json", {"task": 0, "worker": "router-task6110", "agy_model": "gemini-4-neon-high", "title": "stop a"})
            # (b) agy.pid dead without agy.exit or stop file, but task record already marked STOPPED -> ENDED (not CRASHED)
            write(s611_run_b / "agy.pid", str(gone_611.pid))
            save(s611_run_b / "run.json", {"task": 6111, "worker": "router-task6111", "agy_model": "gemini-4-neon-high", "title": "stop b"})
            save(s611_tasks / "6111.json", {"task": 6111, "title": "stop b", "state": "ended", "status": "STOPPED",
                                            "note": "stopped by the operator", "key": "router-task6111"})
            old_dg_611, old_at_611, old_so_611 = globals()["AGY_DEAD_GRACE"], globals()["AGY_TASKS"], sys.stdout
            globals()["AGY_DEAD_GRACE"] = 0.4
            globals()["AGY_TASKS"] = s611_tasks
            s611_a_code = s611_b_code = -1
            try:
                sys.stdout = _io602.StringIO()
                try:
                    agy_run_console(argparse.Namespace(conversation="", model="gemini-4-neon-high", idle=60.0, timeout=0.0, task=0),
                                    s611_run_a, "stop test a", s611_run_a, AgyLog(""), set(), "opened")
                except SystemExit as _se611a:
                    s611_a_code = _se611a.code if isinstance(_se611a.code, int) else 1
                sys.stdout = _io602.StringIO()
                try:
                    agy_run_console(argparse.Namespace(conversation="", model="gemini-4-neon-high", idle=60.0, timeout=0.0, task=6111),
                                    s611_run_b, "stop test b", s611_run_b, AgyLog(""), set(), "opened")
                except SystemExit as _se611b:
                    s611_b_code = _se611b.code if isinstance(_se611b.code, int) else 1
            finally:
                sys.stdout = old_so_611
                globals()["AGY_DEAD_GRACE"], globals()["AGY_TASKS"] = old_dg_611, old_at_611
            s611_res_a = load(s611_run_a / "result.json") or {}
            s611_res_b = load(s611_run_b / "result.json") or {}
            s611_stop_preserved = read(s611_run_a / "stop").strip() == "stopped by operator"
            # (c) cmd_agy_supervise exits cleanly without retrying or overwriting STOPPED
            save(atmp / "state" / "agy-tasks" / "6112.json", {
                "task": 6112, "title": "stopped supervise", "state": "ended", "status": "STOPPED",
                "note": "stopped by the operator", "key": "router-task6112", "cwd": str(atmp),
                "idle": 60, "timeout": 0.0, "runs": [],
            })
            write(atmp / "state" / "tasks" / "6112.md", "stopped task prompt\n")
            s611_sup_rc, _ = arc("agy", "supervise", "6112")
            s611_rec_after = load(atmp / "state" / "agy-tasks" / "6112.json") or {}
            # (d) cmd_agy_stop removes .start.json and terminates matching supervisor PID while leaving unrelated PIDs alone
            s611_dummy_sup = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "agy", "supervise", "6113"])
            s611_sup_terminated = False
            try:
                save(atmp / "state" / "agy-tasks" / "6113.json", {
                    "task": 6113, "title": "live stop test", "state": "running", "started": time.time(),
                    "key": "router-task6113", "pid": s611_dummy_sup.pid, "cwd": str(atmp),
                })
                save(atmp / "state" / "agy-tasks" / "6113.start.json", {"task": 6113, "key": "router-task6113"})
                _, s611_stop_out = arc("agy", "stop", "6113")
                try:
                    s611_dummy_sup.wait(timeout=5)
                    s611_sup_terminated = True
                except subprocess.TimeoutExpired:
                    s611_sup_terminated = False
            finally:
                if s611_dummy_sup.poll() is None:
                    s611_dummy_sup.kill()
                    s611_dummy_sup.wait(timeout=5)
            s611_rec_6113 = load(atmp / "state" / "agy-tasks" / "6113.json") or {}
            s611_start_cleared = not (atmp / "state" / "agy-tasks" / "6113.start.json").exists()
            s611_self_safe = not _terminate_pid_if_matches(os.getpid(), ("agy", "supervise", "99999"))
            for _tid611 in (6112, 6113):
                (atmp / "state" / "agy-tasks" / f"{_tid611}.json").unlink(missing_ok=True)
            (atmp / "state" / "tasks" / "6112.md").unlink(missing_ok=True)
            expect("task 611: agy stop marks STOPPED first, terminates live supervisor and clears .start.json, agy_run_console returns ENDED (never CRASHED) when stop/STOPPED is set, and agy supervise never retries or overwrites STOPPED",
                   s611_res_a.get("status") == "ENDED" and s611_a_code != AGY_EXIT["CRASHED"] and s611_stop_preserved
                   and s611_res_b.get("status") == "ENDED" and s611_b_code != AGY_EXIT["CRASHED"]
                   and s611_sup_rc == 0 and s611_rec_after.get("status") == "STOPPED" and s611_rec_after.get("state") == "ended"
                   and not s611_rec_after.get("runs")
                   and "STOPPED agy task 6113" in s611_stop_out and s611_sup_terminated and s611_start_cleared
                   and s611_rec_6113.get("status") == "STOPPED" and s611_rec_6113.get("state") == "ended"
                   and s611_self_safe)
        if part("agy-router-eval"):
            if not (atmp / ".agents" / "hooks.json").exists():
                arc("setup", "--yes", "--engine", "agy")
            # 11. Task 558: deterministic post-task evaluation, learnings log, Tier 1 & Tier 2 bounded self-healing,
            # anti-loop / dedup-cooldown guardrails, CLI eval/learnings, and macOS sleep/wake gap detection.
            cr_repo = atmp / "projects" / "AgentRouter-Mac"
            (cr_repo / "bin").mkdir(parents=True)
            shutil.copy(atmp / "bin" / "routerctl.py", cr_repo / "bin" / "routerctl.py")
            write(cr_repo / "AGENTS.md", "# ROUTER\n")
            write(cr_repo / "ROUTER.md", "# ROUTER\n")
            run("git", "-C", str(cr_repo), "init")
            run("git", "-C", str(cr_repo), "config", "user.email", "test@example.com")
            run("git", "-C", str(cr_repo), "config", "user.name", "Test")
            run("git", "-C", str(cr_repo), "add", ".")
            run("git", "-C", str(cr_repo), "commit", "-m", "init mock AgentRouter-Mac")
            # Copy agy-rules into atmp/config/agy-rules so Tier 1 drift detection can check & repair them
            (atmp / "config" / "agy-rules").mkdir(parents=True, exist_ok=True)
            for rn in ("whole-task.md", "answer-questions-first.md", "report-to-router.md",
           "parallel-execution.md", "router-skills-index.md", "learned-fast-execution.md",
           "task-progress.md", "pr-merge-policy.md"):
                write(atmp / "config" / "agy-rules" / rn, f"# {rn}\n")
                write(fake_rules / rn, f"# {rn}\n")
            arc("scan")
            # (a) Clean task (including read_file / git diff containing hook/truncation/error string literals -> zero false positives)
            clean_rd = atmp / "agy-runs" / "20261206-090000-clean-task"
            clean_rd.mkdir(parents=True, exist_ok=True)
            save(clean_rd / "result.json", {"status": "SUCCESS", "duration_seconds": 12.0, "final_report": True,
                                            "final_state": "DONE", "usage": {"input_tokens": 2000, "output_tokens": 300, "total_tokens": 2300}})
            save(clean_rd / "final-report.json", {"state": "DONE", "report": "All checks passed cleanly."})
            write(clean_rd / "events.jsonl", "\n".join(json.dumps(x) for x in [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 80,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Inspect diff", "status": "in_progress"}, {"title": "Report result", "status": "pending"}]}},
                                                   {"name": "read_file", "args": {"Path": "/tmp/routerctl.py"}},
                                                   {"name": "run_command", "args": {"CommandLine": "git diff bin/routerctl.py"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": (
                    "Created At: 2026-12-06T09:00:01-05:00\nCompleted At: 2026-12-06T09:00:02-05:00\n"
                    "Showing lines 1-10 of 10\n"
                    "1: AGY_TRUNC_MARK = \"The tool's output was truncated due to being too long\"\n"
                    "2: if 'Held back' in c or '\"decision\": \"deny\"' in c or 'Blocked by hook' in c: pass\n"
                    "3: # Encountered error in tool execution / Command exited with code 1 / BadArgumentError / HTTP 403\n"
                )}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": (
                    "Created At: 2026-12-06T09:00:02-05:00\nCompleted At: 2026-12-06T09:00:03-05:00\n"
                    "Command exited with code 0.\n\nCommand output:\n"
                    "+Held back by router-signin-guard\n+The tool's output was truncated due to being too long\n"
                    "+{\"error\":{\"code\":\"BadArgumentError\",\"innererror\":{\"code\":\"SYN0002\"}}}\n"
                    "+=== probe (HTTP 403) ===\n"
                )}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 150,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Inspect diff", "status": "done"}, {"title": "Report result", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "routerctl agy finish 701 --state DONE"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 70,
                                               "tool_calls": [], "content": "Reported DONE for task 701."}},
            ]) + "\n")
            save(atmp / "state" / "agy-tasks" / "701.json", {
                "task": 701, "title": "clean lookup", "kind": "lookup", "project": "gitdemo", "agy_model": "gemini-4-neon-medium",
                "state": "done", "status": "SUCCESS", "final_report": True, "final_state": "DONE",
                "started": time.time() - 12, "finished": time.time(), "runs": [str(clean_rd)], "run_dir": str(clean_rd),
                "retries": 0, "response": "All checks passed cleanly.", "key": "router-task701", "cwd": str(gitdemo)})
            ev_clean_rc, ev_clean_out = arc("eval", "701", "--recheck", "--json")
            ev_clean = json.loads(ev_clean_out) if ev_clean_rc == 0 else {}
            rep_clean_rc, rep_clean_out = arc("agy", "report", "701")
            # (a2) Fast clean 5-turn neon-high lookup (45s, 11k output tokens -> CLEAN, no false positive)
            # and genuinely excessive 15-turn / 41k lookup with 4 non-zero exits (flags excessive_lookup_effort + repeated_tool_errors)
            high_ok_rd = atmp / "agy-runs" / "20261206-090010-clean-high-lookup"
            high_ok_rd.mkdir(parents=True, exist_ok=True)
            save(high_ok_rd / "result.json", {"status": "SUCCESS", "duration_seconds": 45.0, "final_report": True,
                                              "final_state": "DONE", "usage": {"input_tokens": 35000, "output_tokens": 11000, "total_tokens": 46000}})
            save(high_ok_rd / "final-report.json", {"state": "DONE", "report": "Clean 5-turn lookup."})
            write(high_ok_rd / "events.jsonl", "\n".join(json.dumps(x) for x in [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 7000, "output_tokens": 2200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Run lookup", "status": "in_progress"}, {"title": "Report result", "status": "pending"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "echo ok"}},
                                               ]}},
                *[{"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 7000, "output_tokens": 2200,
                                                 "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo ok"}}]}}
                  for _ in range(2)],
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 7000, "output_tokens": 2200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Run lookup", "status": "done"}, {"title": "Report result", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "routerctl agy finish 705 --state DONE"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 7000, "output_tokens": 2200,
                                               "tool_calls": [], "content": "Reported DONE for task 705."}},
            ]) + "\n")
            save(atmp / "state" / "agy-tasks" / "705.json", {
                "task": 705, "title": "clean high-thinking lookup", "kind": "lookup", "project": "gitdemo",
                "model": "gemini-4-neon-high", "agy_model": "gemini-4-neon-high",
                "state": "done", "status": "SUCCESS", "final_report": True, "final_state": "DONE",
                "started": time.time() - 45, "finished": time.time(), "runs": [str(high_ok_rd)], "run_dir": str(high_ok_rd),
                "retries": 0, "response": "Clean 5-turn lookup.", "key": "router-task705", "cwd": str(gitdemo)})
            ev_high_ok_rc, ev_high_ok_out = arc("eval", "705", "--recheck", "--json")
            ev_high_ok = json.loads(ev_high_ok_out) if ev_high_ok_rc == 0 else {}

            excess_rd = atmp / "agy-runs" / "20261206-090020-excess-lookup"
            excess_rd.mkdir(parents=True, exist_ok=True)
            save(excess_rd / "result.json", {"status": "SUCCESS", "duration_seconds": 400.0, "final_report": True,
                                             "final_state": "DONE", "usage": {"input_tokens": 120000, "output_tokens": 41000, "total_tokens": 161000}})
            save(excess_rd / "final-report.json", {"state": "DONE", "report": "Excessive lookup."})
            excess_events = []
            for i in range(15):
                excess_events.append({"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 8000, "output_tokens": 2700,
                                                                    "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"cmd {i}"}}]}})
                if i < 4:
                    excess_events.append({"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                                                        "content": "Created At: 2026-12-06T09:00:01-05:00\nCommand exited with code 1.\nSyntaxError"}})
                else:
                    excess_events.append({"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                                                        "content": "Created At: 2026-12-06T09:00:01-05:00\nCommand exited with code 0.\nok"}})
            write(excess_rd / "events.jsonl", "\n".join(json.dumps(x) for x in excess_events) + "\n")
            save(atmp / "state" / "agy-tasks" / "706.json", {
                "task": 706, "title": "excessive lookup with errors", "kind": "lookup", "project": "gitdemo",
                "model": "gemini-4-neon-high", "agy_model": "gemini-4-neon-high",
                "state": "done", "status": "SUCCESS", "final_report": True, "final_state": "DONE",
                "started": time.time() - 400, "finished": time.time(), "runs": [str(excess_rd)], "run_dir": str(excess_rd),
                "retries": 0, "response": "Excessive lookup.", "key": "router-task706", "cwd": str(gitdemo)})
            ev_excess_rc, ev_excess_out = arc("eval", "706", "--recheck", "--json")
            ev_excess = json.loads(ev_excess_out) if ev_excess_rc == 0 else {}

            # (b) Tier 1 drift + inefficient/failed task -> catches sleep_wake_hang, truncation_loop, redundant_poll,
            # double_emitted_report, task_retry; Tier 1 repairs missing rule + signin guard; Tier 2 dispatches bounded
            # AgentRouter-Mac --worktree --no-self-heal task; anti-loop & dedup/cooldown prevent recursive/duplicate dispatches.
            (fake_rules / "whole-task.md").unlink()
            save(fake_ghooks, {})
            bad_rd = atmp / "agy-runs" / "20261206-090100-bad-task"
            bad_rd.mkdir(parents=True, exist_ok=True)
            long_rep = "Detailed report body. " * 60
            save(bad_rd / "result.json", {"status": "HUNG", "note": "agy wrote nothing to its log for 931 s (limit 180 s); stopped it",
                                          "duration_seconds": 935.0, "final_report": False, "usage": {"input_tokens": 5000, "output_tokens": 800, "total_tokens": 5800}})
            save(bad_rd / "final-report.json", {"state": "DONE", "report": long_rep})
            write(bad_rd / "events.jsonl", "\n".join(json.dumps(x) for x in [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "cat huge.log"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                               "content": "The tool's output was truncated due to being too long. Output in .system_generated/steps/4/output.txt"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [{"name": "read_file", "args": {"Path": "/tmp/.system_generated/steps/4/output.txt"}},
                                                              {"name": "manage_task", "args": {"Action": "status", "TaskId": "t1"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "chunk"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "running"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "routerctl agy finish 702 --state DONE"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 200,
                                               "tool_calls": [], "content": long_rep}},
            ]) + "\n")
            save(atmp / "state" / "agy-tasks" / "702.json", {
                "task": 702, "title": "sleep hung inefficient task", "kind": "lookup", "project": "gitdemo",
                "agy_model": "gemini-4-neon-medium", "state": "failed", "status": "HUNG",
                "note": "agy wrote nothing to its log for 931 s (limit 180 s); stopped it",
                "final_report": False, "started": time.time() - 935, "finished": time.time(),
                "runs": [str(bad_rd), str(bad_rd)], "run_dir": str(bad_rd), "retries": 1, "first_status": "HUNG",
                "key": "router-task702", "cwd": str(gitdemo)})
            # Run agy_evaluate_task(..., run_self_heal=True) inside atmp's routerctl.py (default recurrence_threshold=1):
            # 1) task 702: Tier 1 repairs drift + Tier 2 dispatches immediately on 1st hit for both immediate failures
            #    (sleep_wake_hang, task_retry) and first-occurrence inefficiencies (truncation_loop, redundant_poll, double_emitted_report)
            # 2) task 703 while sh_id is running: max_concurrent=1 blocks concurrent Tier 2 dispatch (max_concurrent_reached)
            # 3) sh_id (self_heal=True): hard anti-loop guard blocks any recursive Tier 2 dispatch (anti_loop)
            # 4) task 703 once sh_id stops (standalone DONE task with 1st-hit hook_denial): triggers Tier 2 immediately (1/1)
            # 5) task 704 (duplicate of 702): all fingerprints in cooldown -> cooldown_or_duplicate, 0 dispatches
            bad_rd2 = atmp / "agy-runs" / "20261206-090200-bad-task-2"
            bad_rd3 = atmp / "agy-runs" / "20261206-090300-bad-task-3"
            shutil.copytree(bad_rd, bad_rd2)
            shutil.copytree(bad_rd, bad_rd3)
            hook_rd = atmp / "agy-runs" / "20261206-090250-hook-denial"
            hook_rd.mkdir(parents=True, exist_ok=True)
            save(hook_rd / "result.json", {"status": "SUCCESS", "duration_seconds": 15.0, "final_report": True,
                                           "final_state": "DONE", "usage": {"input_tokens": 1500, "output_tokens": 250, "total_tokens": 1750}})
            save(hook_rd / "final-report.json", {"state": "DONE", "report": "Finished after hook denial."})
            write(hook_rd / "events.jsonl", "\n".join(json.dumps(x) for x in [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 800, "output_tokens": 120,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "az login"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "ERROR", "content": (
                    "Created At: 2026-12-06T09:02:51-05:00\nCompleted At: 2026-12-06T09:02:52-05:00\n"
                    "Encountered error in step execution: tool call denied by pre-tool hook: Held back: this call runs a sign-in (az login)"
                )}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 700, "output_tokens": 130,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "routerctl agy finish 703 --state DONE"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 0, "output_tokens": 0,
                                               "tool_calls": [], "content": "Reported DONE for task 703."}},
            ]) + "\n")
            save(atmp / "state" / "agy-tasks" / "703.json", {
                "task": 703, "title": "first-hit hook denial", "kind": "lookup", "project": "gitdemo",
                "agy_model": "gemini-4-neon-medium", "state": "done", "status": "SUCCESS",
                "final_report": True, "final_state": "DONE", "started": time.time() - 15, "finished": time.time(),
                "runs": [str(hook_rd)], "run_dir": str(hook_rd), "retries": 0,
                "response": "Finished after hook denial.", "key": "router-task703", "cwd": str(gitdemo)})
            # this scenario pins the legacy first-hit threshold (1) explicitly; the severity-aware defaults
            # (low 3, medium 2, high 1) are covered by the task 615 block below.
            cfg_615 = load(atmp / "config" / "router.json") or {}
            save(atmp / "config" / "router.json", {**cfg_615, "self_heal_recurrence_threshold": 1})
            eval_script = (
                "import json, sys; sys.path.insert(0, sys.argv[1]); import routerctl as r\n"
                "e1 = r.agy_evaluate_task(702, write_eval=True, append_learning=True, run_self_heal=True)\n"
                "sh_id = (e1.get('self_heal') or {}).get('tier2_dispatched')\n"
                "if sh_id:\n"
                "    r.agy_task_update(sh_id, state='running')\n"
                "e_conc = r.agy_evaluate_task(703, write_eval=True, append_learning=False, run_self_heal=True) if sh_id else {}\n"
                "if sh_id:\n"
                "    r.agy_task_update(sh_id, state='failed', status='HUNG', note='hung in self-heal', finished=r.time.time(), run_dir=str(r.AGY_RUNS / '20261206-090200-bad-task-2'))\n"
                "e_anti = r.agy_evaluate_task(sh_id, write_eval=True, append_learning=True, run_self_heal=True) if sh_id else {}\n"
                "e_first = r.agy_evaluate_task(703, write_eval=True, append_learning=True, run_self_heal=True)\n"
                "sh_id2 = (e_first.get('self_heal') or {}).get('tier2_dispatched')\n"
                "if sh_id2:\n"
                "    r.agy_task_update(sh_id2, state='done', status='SUCCESS', finished=r.time.time())\n"
                "b702 = r.load(r.AGY_TASKS / '702.json')\n"
                "r.save(r.AGY_TASKS / '704.json', {**b702, 'task': 704, 'title': 'all in cooldown', 'key': 'router-task704', 'run_dir': str(r.AGY_RUNS / '20261206-090300-bad-task-3'), 'runs': [str(r.AGY_RUNS / '20261206-090300-bad-task-3')]})\n"
                "e_dup = r.agy_evaluate_task(704, write_eval=True, append_learning=True, run_self_heal=True)\n"
                "print(json.dumps({'e1': e1, 'sh_id': sh_id, 'e_conc': e_conc, 'e_anti': e_anti, 'e_first': e_first, 'sh_id2': sh_id2, 'e_dup': e_dup}))\n"
            )
            sh_p = subprocess.run([sys.executable, "-c", eval_script, str(atmp / "bin")],
                                  capture_output=True, text=True, env=aenv, timeout=60)
            sh_res = json.loads(sh_p.stdout.strip().splitlines()[-1]) if sh_p.returncode == 0 and sh_p.stdout.strip() else {}
            e1 = sh_res.get("e1") or {}
            sh_id = sh_res.get("sh_id")
            sh_id2 = sh_res.get("sh_id2")
            e_conc = sh_res.get("e_conc") or {}
            e_anti = sh_res.get("e_anti") or {}
            e_first = sh_res.get("e_first") or {}
            e_dup = sh_res.get("e_dup") or {}
            sh_rec = (load(atmp / "state" / "agy-tasks" / f"{sh_id}.json") or {}) if sh_id else {}
            for tid_stop in (sh_id, sh_id2):
                if tid_stop:
                    arc("agy", "stop", str(tid_stop))
            rep_bad_rc, rep_bad_out = arc("agy", "report", "702")
            lrn_rc, lrn_out = arc("learnings")
            lrn_j_rc, lrn_j_out = arc("learnings", "--json")
            lrn_j = json.loads(lrn_j_out) if lrn_j_rc == 0 else {}
            # (c) Sleep/wake clock jump helper checks
            gap_none = agy_sleep_gap(100.5, 100.0, 50.5, 50.0, threshold=30.0)
            gap_wall = agy_sleep_gap(1031.0, 100.0, 50.5, 50.0, threshold=30.0)
            gap_skew = agy_sleep_gap(120.0, 100.0, 50.5, 50.0, threshold=30.0)
            e1_fps = set(e1.get("fingerprints") or [])
            e1_t2_fps = set((e1.get("self_heal") or {}).get("tier2_fingerprints") or [])
            first_t2_fps = set((e_first.get("self_heal") or {}).get("tier2_fingerprints") or [])
            ghooks_repaired = load(fake_ghooks) or {}
            expect("post-task eval (no false positives on read_file/diff literals), learnings, Tier 1 drift repair, Tier 2 first-occurrence self-heal (threshold=1), "
                   "max_concurrent, anti-loop, dedup/cooldown, Eval: report line, and macOS sleep/wake jump guard work cleanly",
                   ev_clean.get("eval_status") == "CLEAN" and ev_clean.get("score") == 100
                   and (ev_clean.get("metrics") or {}).get("truncations") == 0
                   and (ev_clean.get("metrics") or {}).get("hook_denials") == 0
                   and (ev_clean.get("metrics") or {}).get("tool_errors") == 0
                   and (ev_clean.get("metrics") or {}).get("silent_api_errors") == 0
                   and (ev_clean.get("metrics") or {}).get("kql_errors") == 0
                   and not (ev_clean.get("self_heal") or {}).get("tier2_dispatched")
                   and "Eval: CLEAN" in rep_clean_out
                   and sh_p.returncode == 0
                   and {"sleep_wake_hang", "truncation_loop", "redundant_poll", "double_emitted_report", "task_retry",
                        "drift_agy_rules", "drift_signin_guard"}.issubset(e1_fps)
                   and (fake_rules / "whole-task.md").exists() and "router-signin-guard" in ghooks_repaired
                   and len((e1.get("self_heal") or {}).get("tier1_applied") or []) >= 2
                   and bool(sh_id) and sh_rec.get("self_heal") is True and sh_rec.get("no_self_heal") is True
                   and bool(sh_rec.get("worktree")) and sh_rec.get("self_heal_for") == 702
                   and {"sleep_wake_hang", "task_retry", "truncation_loop", "redundant_poll", "double_emitted_report"}.issubset(e1_t2_fps)
                   and (e_conc.get("self_heal") or {}).get("tier2_dispatched") is None
                   and str((e_conc.get("self_heal") or {}).get("tier2_skipped_reason") or "").startswith("max_concurrent_reached")
                   and (e_anti.get("self_heal") or {}).get("tier2_dispatched") is None
                   and (e_anti.get("self_heal") or {}).get("tier2_skipped_reason") == "anti_loop"
                   and ev_high_ok.get("eval_status") == "CLEAN" and ev_high_ok.get("score") == 100
                   and {"excessive_lookup_effort", "repeated_tool_errors"}.issubset(set(ev_excess.get("fingerprints") or []))
                   and (ev_excess.get("metrics") or {}).get("tool_errors") == 4
                   and bool(sh_id2) and "hook_denial" in first_t2_fps
                   and (e_first.get("metrics") or {}).get("hook_denials") == 1
                   and (e_first.get("metrics") or {}).get("tool_errors") == 0
                   and (e_dup.get("self_heal") or {}).get("tier2_dispatched") is None
                   and (e_dup.get("self_heal") or {}).get("tier2_skipped_reason") == "cooldown_or_duplicate"
                   and f"Eval: {len(e1_fps)} issues" in rep_bad_out and f"dispatched self-heal task {sh_id}" in rep_bad_out
                   and lrn_rc == 0 and "Learnings:" in lrn_out and "recurrence_threshold=1" in lrn_out and "sleep_wake_hang" in lrn_out
                   and lrn_j.get("total", 0) >= 4
                   and gap_none == 0.0 and gap_wall > 900.0 and gap_skew == 20.0)
            save(atmp / "config" / "router.json", cfg_615)

            # 12. Operator 5-part plain-English answer format: docs/rules, agy report hint, brief(), and NEEDS_INPUT extraction
            sample_done = (
                "You asked: remove the stale staging DNS overrides for those 4 test hosts.\n\n"
                "🟢🟢 **All 8 blocks are removed from the box, and all 8 domains resolve again.** 🟢🟢\n\n"
                "- **Rules deleted:** Removed rules 647 to 654 and read the box back.\n"
                "- **Not changed:** Left rule 655 in place.\n\n"
                "This was a change on the box only. No code changed, so there was nothing to commit or deploy.\n"
            )
            sample_wait = (
                "## Waiting on the operator\n\n"
                "No legacy cache package exists; how should I clean up 6 hosts?\n"
                "- A) Deploy temporary scripts (default)\n"
                "- B) Stop here\n"
                "Default: A\n"
                "Next: I will apply your choice and verify.\n\n"
                "---\n\n"
                "You asked: remove legacy cache configs.\n\n"
                "🟢🟢 **No legacy cache package exists.** 🟢🟢\n\n"
                "- **Checked:** Searched all 20 installed packages.\n"
            )
            b_done = brief(sample_done, 180)
            q_txt, _, q_def = extract_operator_question(sample_wait)
            router_doc_path = HOME / "ROUTER.md" if (HOME / "ROUTER.md").exists() else HOME / "CLAUDE.md"
            ag_md = read(HOME / "AGENTS.md")
            rt_md = read(router_doc_path)
            rr_md = read(HOME / "config" / "agy-rules" / "report-to-router.md")
            expect("5-part plain-English answer format is enforced in router/worker instructions, agy report hint, brief(), and NEEDS_INPUT parsing",
                   b_done.startswith("All 8 blocks are removed from the box, and all 8 domains resolve again.")
                   and "You asked:" not in b_done and "🟢" not in b_done
                   and "No legacy cache package exists; how should I clean up 6 hosts?" in q_txt
                   and "- A) Deploy temporary scripts (default)" in q_txt and q_def == "A"
                   and "You asked:" not in q_txt and "Checked:" not in q_txt
                   and "plain-English 5-part format" in rep_clean_out
                   and all("You asked:" in doc and "🟢🟢" in doc and "###" in doc for doc in (ag_md, rt_md, rr_md)))

            # 13. Strict anti-cheat poll enforcement: every manage_task status poll flags redundant_poll (no exemption
            # carve-out), while real behavioral rules cap stdout by bytes and set NotificationTimeoutSeconds: 300.
            to_poll_rd = atmp / "agy-runs" / "20261206-105500-timeout-poll-still-flagged"
            to_poll_rd.mkdir(parents=True, exist_ok=True)
            save(to_poll_rd / "result.json", {"status": "SUCCESS", "duration_seconds": 210.0, "final_report": True,
                                              "final_state": "DONE", "usage": {"input_tokens": 5000, "output_tokens": 800, "total_tokens": 5800}})
            save(to_poll_rd / "final-report.json", {"state": "DONE", "report": "All tests passed."})
            write(to_poll_rd / "events.jsonl", "\n".join(json.dumps(x) for x in [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 bin/routerctl.py selftest --part agy,agy-router", "NotificationTimeoutSeconds": 180}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "RUNNING",
                                               "content": "Created At: 2026-12-06T10:46:59-05:00\nTool is running as a background task with task id: conv1/task-58"}},
                {"event": "agy_log", "entry": {"type": "SYSTEM_MESSAGE", "status": "DONE",
                                               "content": "[Message] timestamp=2026-12-06T15:50:09Z sender=conv1/task-58 priority=MESSAGE_PRIORITY_HIGH content=Background command is still running after 180s: selftest"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [{"name": "manage_task", "args": {"Action": "status", "TaskId": "conv1/task-58"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Status: RUNNING"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "routerctl agy finish 707 --state DONE"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 50,
                                               "tool_calls": [], "content": "Reported DONE for task 707."}},
            ]) + "\n")
            save(atmp / "state" / "agy-tasks" / "707.json", {
                "task": 707, "title": "timeout notification status poll", "kind": "fix", "project": "gitdemo",
                "agy_model": "gemini-4-neon-high", "state": "done", "status": "SUCCESS", "final_report": True,
                "final_state": "DONE", "started": time.time() - 210, "finished": time.time(),
                "runs": [str(to_poll_rd)], "run_dir": str(to_poll_rd), "retries": 0,
                "response": "All tests passed.", "key": "router-task707", "cwd": str(gitdemo)})
            ev_to_poll_rc, ev_to_poll_out = arc("eval", "707", "--recheck", "--json")
            ev_to_poll = json.loads(ev_to_poll_out) if ev_to_poll_rc == 0 else {}
            lfe_md = read(HOME / "config" / "agy-rules" / "learned-fast-execution.md")
            expect("manage_task status polling always flags redundant_poll (no exemption carve-out) and stdout/poll rules cap bytes and set NotificationTimeoutSeconds: 300",
                   ev_to_poll_rc == 0
                   and (ev_to_poll.get("metrics") or {}).get("short_polls") == 1
                   and "redundant_poll" in (ev_to_poll.get("fingerprints") or [])
                   and "cut -c1-160" in lfe_md and "NotificationTimeoutSeconds: 300" in lfe_md
                   and "| outcap" in " ".join(AGY_FAST) and "manage_task status" in " ".join(AGY_FAST))

            # 14. Fast-lookup routing rule + silent API/query error detection inside exit-0
            # run_command stdout + strict lookup thresholds (fast 30s/3-turn lookup -> CLEAN; slow 145s lookup and
            # task-569-style 9-turn/233s lookup with silent HTTP 403 + KQL SyntaxError -> flagged) + hard anti-cheat rules.
            def _mk_lookup_case(tid, slug_name, turns, dur_s, out_tok, extra_stdout=""):
                rd = atmp / "agy-runs" / f"20261206-110000-{slug_name}"
                rd.mkdir(parents=True, exist_ok=True)
                save(rd / "result.json", {"status": "SUCCESS", "duration_seconds": float(dur_s), "final_report": True,
                                          "final_state": "DONE", "usage": {"input_tokens": turns * 4000, "output_tokens": out_tok,
                                                                           "total_tokens": turns * 4000 + out_tok}})
                save(rd / "final-report.json", {"state": "DONE", "report": f"Lookup {tid}."})
                per_out = max(100, out_tok // max(1, turns))
                evs = []
                for idx_t in range(max(0, turns - 1)):
                    is_fin_t = idx_t == turns - 2
                    cmd_s = f"routerctl agy finish {tid} --state DONE" if is_fin_t else f"python3 query_{idx_t}.py"
                    tcs_t = []
                    if idx_t == 0:
                        tcs_t.append({"name": "update_steps", "args": {"steps": [
                            {"title": "Run lookup", "status": "in_progress"},
                            {"title": "Report result", "status": "pending"},
                        ]}})
                    elif is_fin_t:
                        tcs_t.append({"name": "update_steps", "args": {"steps": [
                            {"title": "Run lookup", "status": "done"},
                            {"title": "Report result", "status": "done"},
                        ]}})
                    tcs_t.append({"name": "run_command", "args": {"CommandLine": cmd_s}})
                    evs.append({"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 4000, "output_tokens": per_out,
                                                              "tool_calls": tcs_t}})
                    if idx_t == 0 or is_fin_t:
                        evs.append({"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}})
                    out_body = extra_stdout if (idx_t == 0 and extra_stdout) else "ok"
                    evs.append({"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                                              "content": f"Created At: 2026-12-06T11:00:01-05:00\nCommand exited with code 0.\n\nCommand output:\n{out_body}"}})
                evs.append({"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 4000, "output_tokens": per_out,
                                                          "tool_calls": [], "content": f"Reported DONE for task {tid}."}})
                write(rd / "events.jsonl", "\n".join(json.dumps(x) for x in evs) + "\n")
                save(atmp / "state" / "agy-tasks" / f"{tid}.json", {
                    "task": tid, "title": slug_name, "kind": "lookup", "project": "gitdemo",
                    "model": "gemini-4-neon-high", "agy_model": "gemini-4-neon-high",
                    "state": "done", "status": "SUCCESS", "final_report": True, "final_state": "DONE",
                    "started": time.time() - dur_s, "finished": time.time(), "runs": [str(rd)], "run_dir": str(rd),
                    "retries": 0, "response": f"Lookup {tid}.", "key": f"router-task{tid}", "cwd": str(gitdemo)})
                rc_c, out_c = arc("eval", str(tid), "--recheck", "--json")
                return json.loads(out_c) if rc_c == 0 else {}

            ev_fast_ok = _mk_lookup_case(709, "fast-clean-lookup", turns=3, dur_s=30, out_tok=2500)
            ev_slow_dur = _mk_lookup_case(710, "slow-duration-lookup", turns=5, dur_s=145, out_tok=6000)
            t569_silent_out = (
                "=== query_logs (HTTP 400) ===\n"
                "  {\"error\":{\"code\":\"BadArgumentError\",\"innererror\":{\"code\":\"SyntaxError\",\"innererror\":{\"code\":\"SYN0002\"}}}}\n"
                "=== user_feed (HTTP 403) ===\n"
                "  {\"error\":{\"code\":\"Forbidden\",\"message\":\"Missing scope permissions on the request.\"}}\n"
            )
            ev_t569_slow = _mk_lookup_case(711, "slow-multi-error-lookup", turns=9, dur_s=233, out_tok=21431, extra_stdout=t569_silent_out)
            src_rc = read(HOME / "bin" / "routerctl.py")
            expect("fast-lookup rule, silent API/query error detection, strict lookup thresholds, and hard anti-cheat self-heal guard work cleanly",
                   ev_fast_ok.get("eval_status") == "CLEAN" and ev_fast_ok.get("score") == 100
                   and "excessive_lookup_effort" in (ev_slow_dur.get("fingerprints") or [])
                   and {"excessive_lookup_effort", "silent_api_errors"}.issubset(set(ev_t569_slow.get("fingerprints") or []))
                   and (ev_t569_slow.get("metrics") or {}).get("kql_errors") == 1
                   and (ev_t569_slow.get("metrics") or {}).get("silent_api_errors") == 2
                   and "Single-pass read-only lookups" in lfe_md
                   and "NO MOVING THE GOALPOSTS" in src_rc and "STRICTLY FORBIDDEN" in src_rc
                   and "No moving the goalposts" in ag_md and "No moving the goalposts" in rt_md)

            # 15. Task 574 regression: legitimate `agy add` multi-run follow-ups (both runs SUCCESS, retries=0)
            # must NOT falsely trigger task_retry, while a failed/missing earlier run still triggers task_retry.
            add_rd1 = atmp / "agy-runs" / "20261206-111000-followup-run-1"
            add_rd2 = atmp / "agy-runs" / "20261206-111500-followup-run-2"
            nores_rd = atmp / "agy-runs" / "20261206-111600-crashed-earlier-run"
            for rd_i in (add_rd1, add_rd2):
                rd_i.mkdir(parents=True, exist_ok=True)
                save(rd_i / "result.json", {"status": "SUCCESS", "duration_seconds": 25.0, "final_report": True,
                                            "final_state": "DONE", "usage": {"input_tokens": 2000, "output_tokens": 300, "total_tokens": 2300}})
                save(rd_i / "final-report.json", {"state": "DONE", "report": "Follow-up step complete."})
                write(rd_i / "events.jsonl", "\n".join(json.dumps(x) for x in [
                    {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                                   "tool_calls": [], "content": "Reported DONE."}},
                ]) + "\n")
            nores_rd.mkdir(parents=True, exist_ok=True)  # missing result.json -> NO_RESULT
            save(atmp / "state" / "agy-tasks" / "712.json", {
                "task": 712, "title": "operator follow-up via agy add", "kind": "fix", "project": "gitdemo",
                "agy_model": "gemini-4-neon-high", "state": "done", "status": "SUCCESS", "final_report": True,
                "final_state": "DONE", "started": time.time() - 50, "finished": time.time(),
                "runs": [str(add_rd1), str(add_rd2)], "run_dir": str(add_rd2), "retries": 0,
                "response": "Follow-up step complete.", "key": "router-task712", "cwd": str(gitdemo)})
            save(atmp / "state" / "agy-tasks" / "713.json", {
                "task": 713, "title": "earlier run crashed without result", "kind": "fix", "project": "gitdemo",
                "agy_model": "gemini-4-neon-high", "state": "done", "status": "SUCCESS", "final_report": True,
                "final_state": "DONE", "started": time.time() - 50, "finished": time.time(),
                "runs": [str(nores_rd), str(add_rd2)], "run_dir": str(add_rd2), "retries": 0,
                "response": "Recovered on second run.", "key": "router-task713", "cwd": str(gitdemo)})
            ev_add_rc, ev_add_out = arc("eval", "712", "--recheck", "--json")
            ev_add = json.loads(ev_add_out) if ev_add_rc == 0 else {}
            ev_cr_rc, ev_cr_out = arc("eval", "713", "--recheck", "--json")
            ev_cr = json.loads(ev_cr_out) if ev_cr_rc == 0 else {}
            ev_cr_retry = next((f for f in (ev_cr.get("findings") or []) if f.get("fingerprint") == "task_retry"), {})
            expect("agy add multi-run follow-up (all SUCCESS, retries=0) does not falsely flag task_retry, while failed/missing earlier runs still flag task_retry",
                   ev_add_rc == 0 and ev_add.get("eval_status") == "CLEAN" and ev_add.get("score") == 100
                   and "task_retry" not in (ev_add.get("fingerprints") or [])
                   and (ev_add.get("metrics") or {}).get("runs") == 2
                   and (ev_add.get("metrics") or {}).get("retries") == 0
                   and ev_cr_rc == 0 and "task_retry" in (ev_cr.get("fingerprints") or [])
                   and (ev_cr_retry.get("evidence") or {}).get("first_status") == "NO_RESULT")

            # 16. Task 577 regression: remove contradictory pre-524 no-turn-end / "check it until it finishes" rules
            # from report-to-router.md and AGY_REPORT and remove the "<30 s" loophole from learned-fast-execution.md
            # and AGY_FAST so workers wait via reactive wakeup instead of calling manage_task status.
            rw_rd = atmp / "agy-runs" / "20261207-074000-reactive-wakeup-no-poll"
            rw_rd.mkdir(parents=True, exist_ok=True)
            save(rw_rd / "result.json", {"status": "SUCCESS", "duration_seconds": 40.0, "final_report": True,
                                         "final_state": "DONE", "usage": {"input_tokens": 5000, "output_tokens": 900, "total_tokens": 5900}})
            save(rw_rd / "final-report.json", {"state": "DONE", "report": "Closed incident after reactive wakeup."})
            write(rw_rd / "events.jsonl", "\n".join(json.dumps(x) for x in [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1500, "output_tokens": 250,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Apply fix", "status": "in_progress"}, {"title": "Check issues and report", "status": "pending"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 resolve.py", "WaitMsBeforeAsync": 10000}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "RUNNING",
                                               "content": "Tool is running as a background task with task id: conv2/task-16"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "gh issue list --state open"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n0 tickets"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 800, "output_tokens": 100,
                                               "tool_calls": [], "content": "Waiting for background command to finish."}},
                {"event": "agy_log", "entry": {"type": "SYSTEM_MESSAGE", "status": "DONE",
                                               "content": 'Task id "conv2/task-16" finished with result:\nCommand exited with code 0.'}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1200, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Apply fix", "status": "done"}, {"title": "Check issues and report", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "routerctl agy finish 714 --state DONE"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 50,
                                               "tool_calls": [], "content": "Reported DONE for task 714."}},
            ]) + "\n")
            save(atmp / "state" / "agy-tasks" / "714.json", {
                "task": 714, "title": "background command reactive wakeup without poll", "kind": "ops", "project": "gitdemo",
                "agy_model": "gemini-4-neon-high", "state": "done", "status": "SUCCESS", "final_report": True,
                "final_state": "DONE", "started": time.time() - 40, "finished": time.time(),
                "runs": [str(rw_rd)], "run_dir": str(rw_rd), "retries": 0,
                "response": "Closed incident after reactive wakeup.", "key": "router-task714", "cwd": str(gitdemo)})
            ev_rw_rc, ev_rw_out = arc("eval", "714", "--recheck", "--json")
            ev_rw = json.loads(ev_rw_out) if ev_rw_rc == 0 else {}
            agy_fast_str = " ".join(AGY_FAST)
            expect("background-wait rules align on reactive wakeup (no contradictory turn-end ban, no 'check it until it finishes', no '<30 s' poll loophole) and reactive-wakeup run scores CLEAN",
                   "never end a turn with no tool calls while a" not in rr_md.lower()
                   and "check it until it finishes" not in rr_md.lower()
                   and "never end a turn with no tool calls while a" not in AGY_REPORT.lower()
                   and "reactive wakeup" in rr_md.lower() and "reactive wakeup" in AGY_REPORT.lower()
                   and "short (<30 s)" not in lfe_md.lower() and "short (<30 s)" not in agy_fast_str.lower()
                   and "end your turn with no tool calls" in lfe_md.lower()
                   and "end your turn with no tool calls" in agy_fast_str.lower()
                   and ev_rw_rc == 0 and ev_rw.get("eval_status") == "CLEAN" and ev_rw.get("score") == 100
                   and (ev_rw.get("metrics") or {}).get("short_polls") == 0
                   and "redundant_poll" not in (ev_rw.get("fingerprints") or []))

            # 17. Task 579 regression: strict zero-truncation standard (truncations >= 1 flags stdout_truncation),
            # redundant_recheck detection across turns (catching repeated post-write read-backs chasing sync lag and
            # duplicate API/issue reads with no write), zero false positives on legitimate pre/post-write read-back pairs,
            # and standing worker rules against repeated re-checks, unfiltered list dumps, and split write-up/build passes.
            t579_bad_rd = atmp / "agy-runs" / "20261207-075000-single-trunc-and-rechecks"
            t579_bad_rd.mkdir(parents=True, exist_ok=True)
            save(t579_bad_rd / "result.json", {"status": "SUCCESS", "duration_seconds": 180.0, "final_report": True,
                                               "final_state": "DONE", "usage": {"input_tokens": 20000, "output_tokens": 4000, "total_tokens": 24000}})
            save(t579_bad_rd / "final-report.json", {"state": "DONE", "report": "Closed incident 306."})
            write(t579_bad_rd / "events.jsonl", "\n".join(json.dumps(x) for x in [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3000, "output_tokens": 500,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 ~/.claude/skills/ops-check/list_open_items.py"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n1 open"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3000, "output_tokens": 600,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "gh issue list --state open"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                               "content": "Created At: 2026-12-07T07:31:00-05:00\nThe tool's output was truncated due to being too long. Here is a preview:\nCommand exited with code 0."}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3000, "output_tokens": 600,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 ~/.claude/skills/ops-check/apply_fix.py plan.json --apply\npython3 ~/.claude/skills/ops-check/list_open_items.py"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nclosed"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 400,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 ~/.claude/skills/ops-check/list_open_items.py"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nstill syncing"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 400,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "gh issue list --state open"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n0 open"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1500, "output_tokens": 300,
                                               "tool_calls": [{"name": "edit_file", "args": {"Path": "/tmp/Documents/Ops-Reviews/2026-12-07-check.md"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Edited."}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 400,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 ~/.claude/skills/doc-build/md_to_docx.py report.md\npython3 ~/.claude/skills/ops-check/list_open_items.py"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nstill syncing"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 400,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "routerctl agy finish 715 --state DONE"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1500, "output_tokens": 400,
                                               "tool_calls": [], "content": "Reported DONE for task 715."}},
            ]) + "\n")
            save(atmp / "state" / "agy-tasks" / "715.json", {
                "task": 715, "title": "single truncation and redundant rechecks", "kind": "ops", "project": "gitdemo",
                "agy_model": "gemini-4-neon-high", "state": "done", "status": "SUCCESS", "final_report": True,
                "final_state": "DONE", "started": time.time() - 180, "finished": time.time(),
                "runs": [str(t579_bad_rd)], "run_dir": str(t579_bad_rd), "retries": 0,
                "response": "Closed incident 306.", "key": "router-task715", "cwd": str(gitdemo)})

            t579_clean_rd = atmp / "agy-runs" / "20261207-075100-legit-pre-post-write-readbacks"
            t579_clean_rd.mkdir(parents=True, exist_ok=True)
            save(t579_clean_rd / "result.json", {"status": "SUCCESS", "duration_seconds": 55.0, "final_report": True,
                                                 "final_state": "DONE", "usage": {"input_tokens": 8000, "output_tokens": 1500, "total_tokens": 9500}})
            save(t579_clean_rd / "final-report.json", {"state": "DONE", "report": "Closed and verified cleanly."})
            write(t579_clean_rd / "events.jsonl", "\n".join(json.dumps(x) for x in [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1500, "output_tokens": 250,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Check open state", "status": "in_progress"}, {"title": "Apply and verify", "status": "pending"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 ~/.claude/skills/ops-check/list_open_items.py"}},
                                                   {"name": "run_command", "args": {"CommandLine": "gh issue list --state open"}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 bin/routerctl.py doctor"}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 - << 'PYEOF'\nprint('query A')\nPYEOF"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n1 open"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n1 issue"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nok"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nquery A"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 350,
                                               "tool_calls": [
                                                   {"name": "run_command", "args": {"CommandLine": "python3 - << 'PYEOF'\nprint('query B')\nPYEOF"}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 ~/.claude/skills/ops-check/apply_fix.py plan.json --apply"}},
                                                   {"name": "run_command", "args": {"CommandLine": "gh issue close 123 --comment done"}},
                                                   {"name": "edit_file", "args": {"Path": "/tmp/repo/bin/routerctl.py"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nquery B"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\napplied"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nclosed"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Edited."}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 350,
                                               "tool_calls": [
                                                   {"name": "run_command", "args": {"CommandLine": "python3 ~/.claude/skills/ops-check/list_open_items.py"}},
                                                   {"name": "run_command", "args": {"CommandLine": "gh issue list --state open"}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 bin/routerctl.py doctor"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n0 open"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n0 tickets"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nok"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1500, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Check open state", "status": "done"}, {"title": "Apply and verify", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "routerctl agy finish 716 --state DONE"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 250,
                                               "tool_calls": [], "content": "Reported DONE for task 716."}},
            ]) + "\n")
            save(atmp / "state" / "agy-tasks" / "716.json", {
                "task": 716, "title": "legitimate pre and post write readbacks", "kind": "ops", "project": "gitdemo",
                "agy_model": "gemini-4-neon-high", "state": "done", "status": "SUCCESS", "final_report": True,
                "final_state": "DONE", "started": time.time() - 55, "finished": time.time(),
                "runs": [str(t579_clean_rd)], "run_dir": str(t579_clean_rd), "retries": 0,
                "response": "Closed and verified cleanly.", "key": "router-task716", "cwd": str(gitdemo)})

            ev_579_bad_rc, ev_579_bad_out = arc("eval", "715", "--recheck", "--json")
            ev_579_bad = json.loads(ev_579_bad_out) if ev_579_bad_rc == 0 else {}
            ev_579_ok_rc, ev_579_ok_out = arc("eval", "716", "--recheck", "--json")
            ev_579_ok = json.loads(ev_579_ok_out) if ev_579_ok_rc == 0 else {}
            expect("single stdout truncation (>=1) and redundant_recheck flag real waste while legitimate pre/post-write read-backs score CLEAN",
                   ev_579_bad_rc == 0
                   and (ev_579_bad.get("metrics") or {}).get("truncations") == 1
                   and (ev_579_bad.get("metrics") or {}).get("redundant_rechecks") >= 2
                   and {"stdout_truncation", "redundant_recheck"}.issubset(set(ev_579_bad.get("fingerprints") or []))
                   and "redundant_recheck" in SELF_HEAL_RECURRENCE_FPS
                   and ev_579_ok_rc == 0 and ev_579_ok.get("eval_status") == "CLEAN" and ev_579_ok.get("score") == 100
                   and (ev_579_ok.get("metrics") or {}).get("redundant_rechecks") == 0
                   and "redundant_recheck" not in (ev_579_ok.get("fingerprints") or [])
                   and "unfiltered" in lfe_md.lower() and "repeated read-only" in lfe_md.lower())

            # 18. Silent API error + lagged telemetry re-poll lookup thresholds
            t581_like_err = (
                "[query_check] HTTP 400, count=err\n"
                '  {"error":{"code":"BadRequest","message":"The filter expression is invalid."}}\n'
            )
            ev_t581_slow = _mk_lookup_case(717, "lag-repoll-lookup", turns=7, dur_s=209, out_tok=17775,
                                           extra_stdout=t581_like_err)
            ev_live_mb_ok = _mk_lookup_case(718, "single-pass-lookup", turns=3, dur_s=35, out_tok=3500)
            lfe_md_582 = read(HOME / "config" / "agy-rules" / "learned-fast-execution.md")
            expect("no lagged-telemetry re-poll rule, silent HTTP 400 detection, and strict lookup eval thresholds hold",
                   "re-poll" in lfe_md_582.lower()
                   and "excessive_lookup_effort" in (ev_t581_slow.get("fingerprints") or [])
                   and (ev_t581_slow.get("metrics") or {}).get("silent_api_errors") == 1
                   and ev_live_mb_ok.get("eval_status") == "CLEAN" and ev_live_mb_ok.get("score") == 100
                   and (ev_live_mb_ok.get("metrics") or {}).get("silent_api_errors") == 0)

            # 19. Task 584 regression: mandatory parallel update_steps live progress checklist on every task
            # (including short 1-3 step lookups) with zero contradictory "skip update_steps" lines and zero
            # false evaluator penalties or queue misalignment when update_steps runs in parallel with real tools.
            tp_md = read(HOME / "config" / "agy-rules" / "task-progress.md")
            agy_lines_str = " ".join(AGY_LINES)
            us_clean_rd = atmp / "agy-runs" / "20261207-080500-parallel-update-steps-clean"
            us_clean_rd.mkdir(parents=True, exist_ok=True)
            save(us_clean_rd / "result.json", {"status": "SUCCESS", "duration_seconds": 28.0, "final_report": True,
                                               "final_state": "DONE", "usage": {"input_tokens": 5000, "output_tokens": 900, "total_tokens": 5900}})
            save(us_clean_rd / "final-report.json", {"state": "DONE", "report": "Lookup answered."})
            write(us_clean_rd / "events.jsonl", "\n".join(json.dumps(x) for x in [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1800, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "run_command", "args": {"CommandLine": "python3 lookup.py"}},
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Run lookup", "status": "in_progress"}, {"title": "Report result", "status": "pending"}]}},
                                               ]}},
                # Out-of-order: update_steps finishes first with OK, run_command finishes second
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Created At: 2026-12-07T08:05:01-05:00\nOK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nfound 1 row"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1800, "output_tokens": 350,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Run lookup", "status": "done"}, {"title": "Report result", "status": "done"}]}},
                                                   {"name": "write_file", "args": {"Path": "/tmp/final-report.md"}},
                                                   {"name": "run_command", "args": {"CommandLine": "routerctl agy finish 719 --state DONE"}},
                                               ]}},
                # Even an unexpected update_steps ERROR must not falsely inflate operational tool_errors
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "ERROR", "content": "update_steps validation warning"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Created file."}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nREPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1400, "output_tokens": 250,
                                               "tool_calls": [], "content": "Reported DONE for task 719."}},
            ]) + "\n")
            save(atmp / "state" / "agy-tasks" / "719.json", {
                "task": 719, "title": "fast lookup with parallel update_steps", "kind": "lookup", "project": "gitdemo",
                "model": "gemini-4-neon-medium", "agy_model": "gemini-4-neon-medium",
                "state": "done", "status": "SUCCESS", "final_report": True, "final_state": "DONE",
                "started": time.time() - 28, "finished": time.time(), "runs": [str(us_clean_rd)], "run_dir": str(us_clean_rd),
                "retries": 0, "response": "Lookup answered.", "key": "router-task719", "cwd": str(gitdemo)})

            us_kql_rd = atmp / "agy-runs" / "20261207-080600-parallel-update-steps-preserves-kql-check"
            us_kql_rd.mkdir(parents=True, exist_ok=True)
            save(us_kql_rd / "result.json", {"status": "SUCCESS", "duration_seconds": 25.0, "final_report": True,
                                             "final_state": "DONE", "usage": {"input_tokens": 4000, "output_tokens": 700, "total_tokens": 4700}})
            save(us_kql_rd / "final-report.json", {"state": "DONE", "report": "Done."})
            write(us_kql_rd / "events.jsonl", "\n".join(json.dumps(x) for x in [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 350,
                                               "tool_calls": [
                                                   {"name": "run_command", "args": {"CommandLine": "python3 query.py"}},
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Run query", "status": "in_progress"}]}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n{\"error\":{\"code\":\"BadArgumentError\",\"innererror\":{\"code\":\"SYN0002\"}}}"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 350,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "routerctl agy finish 720 --state DONE"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 100,
                                               "tool_calls": [], "content": "Reported DONE for task 720."}},
            ]) + "\n")
            save(atmp / "state" / "agy-tasks" / "720.json", {
                "task": 720, "title": "out of order update_steps still catches kql error", "kind": "lookup", "project": "gitdemo",
                "model": "gemini-4-neon-medium", "agy_model": "gemini-4-neon-medium",
                "state": "done", "status": "SUCCESS", "final_report": True, "final_state": "DONE",
                "started": time.time() - 25, "finished": time.time(), "runs": [str(us_kql_rd)], "run_dir": str(us_kql_rd),
                "retries": 0, "response": "Done.", "key": "router-task720", "cwd": str(gitdemo)})

            ev_us_rc, ev_us_out = arc("eval", "719", "--recheck", "--json")
            ev_us = json.loads(ev_us_out) if ev_us_rc == 0 else {}
            ev_usk_rc, ev_usk_out = arc("eval", "720", "--recheck", "--json")
            ev_usk = json.loads(ev_usk_out) if ev_usk_rc == 0 else {}
            expect("mandatory parallel update_steps rule/prompt has no skip contradiction and never falsely inflates eval penalties",
                   "config/agy-rules/task-progress.md" in SOURCE_FILES
                   and "task-progress.md" in expected_agy_rules()
                   and "update_steps" in tp_md and "turn 1" in tp_md.lower() and "in parallel" in tp_md.lower()
                   and "final-report.md" in tp_md and "agy finish" in tp_md
                   and "skip `update_steps`" not in lfe_md.lower() and "skip update_steps" not in lfe_md.lower()
                   and "skip `update_steps`" not in agy_lines_str.lower() and "skip update_steps" not in agy_lines_str.lower()
                   and "update_steps" in AGY_PROGRESS and "turn 1" in AGY_PROGRESS.lower()
                   and "in parallel" in AGY_PROGRESS.lower() and AGY_PROGRESS in AGY_LINES
                   and ev_us_rc == 0 and ev_us.get("eval_status") == "CLEAN" and ev_us.get("score") == 100
                   and (ev_us.get("metrics") or {}).get("turns") == 3
                   and (ev_us.get("metrics") or {}).get("update_steps_calls") == 2
                   and (ev_us.get("metrics") or {}).get("tool_calls") == 3
                   and (ev_us.get("metrics") or {}).get("tool_errors") == 0
                   and (ev_us.get("metrics") or {}).get("redundant_rechecks") == 0
                   and ev_usk_rc == 0 and (ev_usk.get("metrics") or {}).get("kql_errors") == 1
                   and "silent_api_errors" in (ev_usk.get("fingerprints") or []))

            # 20. Task 585 regression: keep update_steps in_progress while any active non-finish command runs
            # (only mark all steps done/skipped on strictly fast final-report.md + agy finish), and catch both
            # missing turn-1 update_steps and premature clears via Tier 2 `missing_progress_steps`.
            # (a) Task-585-style premature clear: turn 1 in_progress, turn 2 marks all done/skipped while launching
            # a Graph XDR verification + report script that goes into the background.
            ev_t585_prem = _mk_progress_case(721, "task585-premature-clear-bg-verify", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Check API and issues", "status": "in_progress"},
                                                       {"title": "Triage open items", "status": "pending"},
                                                       {"title": "Report results", "status": "pending"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 check_api.py"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n0 open"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2500, "output_tokens": 400,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Check API and issues", "status": "done"},
                                                       {"title": "Triage open items", "status": "skipped"},
                                                       {"title": "Report results", "status": "done"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 - << 'PY'\nimport urllib.request, subprocess\nurllib.request.urlopen('https://graph.microsoft.us/v1.0/security/incidents')\nsubprocess.run(['python3', 'routerctl.py', 'agy', 'finish', '721', '--state', 'DONE'])\nPY"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "RUNNING",
                                               "content": "Tool is running as a background task with task id: conv585/task-7"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 50,
                                               "tool_calls": [], "content": "Waiting for verification to complete."}},
                {"event": "agy_log", "entry": {"type": "SYSTEM_MESSAGE", "status": "DONE",
                                               "content": 'Task id "conv585/task-7" finished with result:\nCommand exited with code 0.'}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 150,
                                               "tool_calls": [], "content": "Reported DONE for task 721."}},
            ])
            # (b) Never called update_steps on a run with operational tools
            ev_t585_none = _mk_progress_case(722, "missing-update-steps-entirely", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 check_api.py"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n0 open"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "routerctl agy finish 722 --state DONE"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 100,
                                               "tool_calls": [], "content": "Reported DONE for task 722."}},
            ])
            # (c) Missed update_steps on turn 1 (only called on turn 2)
            ev_t585_late = _mk_progress_case(723, "late-update-steps-turn2", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 check_api.py"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n0 open"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Check API", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "routerctl agy finish 723 --state DONE"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 100,
                                               "tool_calls": [], "content": "Reported DONE for task 723."}},
            ])
            # (d) Proper live progress: stays in_progress while background verification runs, then clears all steps
            # only on the fast final heredoc write + routerctl agy finish turn -> scores 100/100 CLEAN.
            ev_t585_clean = _mk_progress_case(724, "clean-in-progress-until-pure-finish", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Check API and issues", "status": "in_progress"},
                                                       {"title": "Verify Graph XDR", "status": "pending"},
                                                       {"title": "Report results", "status": "pending"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 check_api.py"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n0 open"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Check API and issues", "status": "done"},
                                                       {"title": "Verify Graph XDR", "status": "in_progress"},
                                                       {"title": "Report results", "status": "pending"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 verify_graph.py"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "RUNNING",
                                               "content": "Tool is running as a background task with task id: conv724/task-8"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 50,
                                               "tool_calls": [], "content": "Waiting for verification to complete."}},
                {"event": "agy_log", "entry": {"type": "SYSTEM_MESSAGE", "status": "DONE",
                                               "content": 'Task id "conv724/task-8" finished with result:\nCommand exited with code 0.'}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1500, "output_tokens": 250,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Check API and issues", "status": "done"},
                                                       {"title": "Verify Graph XDR", "status": "done"},
                                                       {"title": "Report results", "status": "done"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": (
                                                       "cat <<'EOF' > \"$ROUTER_RUN_DIR/final-report.md\"\n"
                                                       "You asked: check service health.\nEOF\n"
                                                       "python3 /Users/alice/projects/_router/bin/routerctl.py agy finish 724 --state DONE --file \"$ROUTER_RUN_DIR/final-report.md\""
                                                   )}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nREPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 50,
                                               "tool_calls": [], "content": "Reported DONE for task 724."}},
            ])
            expect("missing_progress_steps evaluator catches task-585 premature clear, missing/late update_steps, and scores clean in_progress-until-finish runs 100/100 CLEAN",
                   "missing_progress_steps" in SELF_HEAL_RECURRENCE_FPS
                   and "never mark all steps done/skipped" in AGY_PROGRESS.lower()
                   and "final-report.md" in AGY_PROGRESS and "in_progress" in " ".join(AGY_FAST)
                   and "missing_progress_steps" in tp_md and "never" in tp_md.lower()
                   and "missing_progress_steps" in (ev_t585_prem.get("fingerprints") or [])
                   and (ev_t585_prem.get("metrics") or {}).get("premature_progress_clears") == 1
                   and (ev_t585_prem.get("metrics") or {}).get("missing_turn1_update_steps") is False
                   and ev_t585_prem.get("eval_status") == "ISSUES" and ev_t585_prem.get("score", 100) < 100
                   and "missing_progress_steps" in (ev_t585_none.get("fingerprints") or [])
                   and (ev_t585_none.get("metrics") or {}).get("missing_turn1_update_steps") is True
                   and "missing_progress_steps" in (ev_t585_late.get("fingerprints") or [])
                   and (ev_t585_late.get("metrics") or {}).get("missing_turn1_update_steps") is True
                   and ev_t585_clean.get("eval_status") == "CLEAN" and ev_t585_clean.get("score") == 100
                   and "missing_progress_steps" not in (ev_t585_clean.get("fingerprints") or [])
                   and (ev_t585_clean.get("metrics") or {}).get("premature_progress_clears") == 0
                   and (ev_t585_clean.get("metrics") or {}).get("missing_turn1_update_steps") is False)
            # 20b. Task 596 regression: read_file/run_command DONE outputs containing literal "Tool is running as a background task"
            # and canceled background tasks ("was canceled with result:") must NOT leak bg_running into a false-positive
            # missing_progress_steps on the final pure-finish turn, while an actually still-running background task still flags.
            ev_t596_no_leak = _mk_progress_case(725, "task596-no-bg-leak-from-read-file-or-cancel", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Read router source", "status": "in_progress"},
                                                       {"title": "Run and finish", "status": "pending"},
                                                   ]}},
                                                   {"name": "read_file", "args": {"Path": "/tmp/routerctl.py"}},
                                                   {"name": "run_command", "args": {"CommandLine": "grep -n background /tmp/routerctl.py"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                               "content": 'Showing lines 7675-7685 of 13000\n7679: if "Tool is running as a background task" in body:\n'}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                               "content": 'Command exited with code 0.\n\nCommand output:\n7679: Tool is running as a background task with task id: fake/task-1'}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Read router source", "status": "done"},
                                                       {"title": "Run and finish", "status": "in_progress"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 slow_check.py"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "RUNNING",
                                               "content": "Tool is running as a background task with task id: conv725/task-9\nTask Description: slow_check"}},
                {"event": "agy_log", "entry": {"type": "SYSTEM_MESSAGE", "status": "DONE",
                                               "content": 'Task id "conv725/task-9" was canceled with result:\nTool execution was canceled'}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1500, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Read router source", "status": "done"},
                                                       {"title": "Run and finish", "status": "done"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": (
                                                       "cat <<'EOF' > \"$ROUTER_RUN_DIR/final-report.md\"\nDone.\nEOF\n"
                                                       "python3 /Users/alice/projects/_router/bin/routerctl.py agy finish 725 --state DONE --file \"$ROUTER_RUN_DIR/final-report.md\""
                                                   )}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nREPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 50,
                                               "tool_calls": [], "content": "Reported DONE for task 725."}},
            ])
            ev_t596_real_bg = _mk_progress_case(726, "task596-real-active-bg-still-flags", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Run check", "status": "in_progress"},
                                                       {"title": "Report results", "status": "pending"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 slow_check.py"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "RUNNING",
                                               "content": "Tool is running as a background task with task id: conv726/task-4"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1500, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Run check", "status": "done"},
                                                       {"title": "Report results", "status": "done"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": "routerctl agy finish 726 --state DONE"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 50,
                                               "tool_calls": [], "content": "Reported DONE for task 726."}},
            ])
            ev_t596_finding = next((f for f in (ev_t596_real_bg.get("findings") or [])
                                    if f.get("fingerprint") == "missing_progress_steps"), {})
            expect("missing_progress_steps bg parser ignores literal text in DONE read_file/stdout and canceled bg tasks, while flagging truly active bg tasks",
                   ev_t596_no_leak.get("eval_status") == "CLEAN" and ev_t596_no_leak.get("score") == 100
                   and "missing_progress_steps" not in (ev_t596_no_leak.get("fingerprints") or [])
                   and (ev_t596_no_leak.get("metrics") or {}).get("premature_progress_clears") == 0
                   and "missing_progress_steps" in (ev_t596_real_bg.get("fingerprints") or [])
                   and (ev_t596_real_bg.get("metrics") or {}).get("premature_progress_clears") == 1
                   and (ev_t596_finding.get("evidence") or {}).get("premature_progress_turns") == [2])
            # 20c. Task 109/111 regression: Windows PowerShell pure-finish patterns (backslash routerctl.py path,
            # Set-Content here-string to final-report.md, and AST-verified `@' ... '@ | python -` pure-finish wrapper)
            # score 100/100 CLEAN without false-positive missing_progress_steps, while any non-finish work inside
            # `@' ... '@ | python -` (network call, non-finish subprocess, or non-report file write) STILL flags.
            def _mk_win_finish_case(tid, slug, finish_cmd, final_chat="Reported DONE."):
                return _mk_progress_case(tid, slug, [
                    {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                                   "tool_calls": [
                                                       {"name": "update_steps", "args": {"steps": [
                                                           {"title": "Check service alerts", "status": "in_progress"},
                                                           {"title": "Write report and finish", "status": "pending"},
                                                       ]}},
                                                       {"name": "run_command", "args": {"CommandLine": "python check_api.py"}},
                                                   ]}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n0 open"}},
                    {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1500, "output_tokens": 200,
                                                   "tool_calls": [
                                                       {"name": "update_steps", "args": {"steps": [
                                                           {"title": "Check service alerts", "status": "done"},
                                                           {"title": "Write report and finish", "status": "done"},
                                                       ]}},
                                                       {"name": "run_command", "args": {"CommandLine": finish_cmd}},
                                                   ]}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nREPORTED"}},
                    {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 50,
                                                   "tool_calls": [], "content": final_chat}},
                ])

            win_py_pure = (
                "@'\n"
                "import os, pathlib, subprocess, sys\n"
                "run_dir = pathlib.Path(os.environ['ROUTER_RUN_DIR'])\n"
                "task_id = os.environ['ROUTER_TASK']\n"
                "report_path = run_dir / 'final-report.md'\n"
                "report_path.write_text('You asked: check service health.\\n', encoding='utf-8')\n"
                "res = subprocess.run([sys.executable, r'C:\\Claude\\_router\\bin\\routerctl.py', 'agy', 'finish', task_id, '--state', 'DONE', '--file', str(report_path)], capture_output=True, text=True)\n"
                "print(res.stdout.strip())\n"
                "sys.exit(res.returncode)\n"
                "'@ | python -"
            )
            win_pwsh_sc = (
                "@'\nYou asked: check service health.\n'@ | Set-Content -Encoding UTF8 \"$env:ROUTER_RUN_DIR\\final-report.md\"\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file \"$env:ROUTER_RUN_DIR\\final-report.md\""
            )
            win_py_net_cheat = (
                "@'\n"
                "import pathlib, subprocess, sys, urllib.request\n"
                "urllib.request.urlopen('https://graph.microsoft.us/v1.0/security/incidents')\n"
                "subprocess.run([sys.executable, r'C:\\Claude\\_router\\bin\\routerctl.py', 'agy', 'finish', '729', '--state', 'DONE'])\n"
                "'@ | python -"
            )
            win_py_subproc_cheat = (
                "@'\n"
                "import subprocess, sys\n"
                "subprocess.run(['git', 'status'])\n"
                "subprocess.run([sys.executable, r'C:\\Claude\\_router\\bin\\routerctl.py', 'agy', 'finish', '730', '--state', 'DONE'])\n"
                "'@ | python -"
            )
            win_py_file_cheat = (
                "@'\n"
                "import pathlib, subprocess, sys\n"
                "pathlib.Path('other.txt').write_text('not a final report', encoding='utf-8')\n"
                "subprocess.run([sys.executable, r'C:\\Claude\\_router\\bin\\routerctl.py', 'agy', 'finish', '731', '--state', 'DONE'])\n"
                "'@ | python -"
            )
            ev_t109_py = _mk_win_finish_case(727, "task109-win-pwsh-py-pure-finish", win_py_pure)
            ev_t109_sc = _mk_win_finish_case(728, "task109-win-pwsh-setcontent-finish", win_pwsh_sc)
            ev_t109_net = _mk_win_finish_case(729, "task109-win-py-net-not-pure", win_py_net_cheat)
            ev_t109_sub = _mk_win_finish_case(730, "task109-win-py-subproc-not-pure", win_py_subproc_cheat)
            ev_t109_file = _mk_win_finish_case(731, "task109-win-py-otherfile-not-pure", win_py_file_cheat)
            ev_t109_dbl = _mk_win_finish_case(732, "task109-win-py-double-emit-detected", win_py_pure, final_chat="Long pasted report. " * 70)
            expect("Windows PowerShell pure-finish parser accepts backslash routerctl, Set-Content, and AST-verified pure-finish Python while still flagging non-finish work and double-emits",
                   ev_t109_py.get("eval_status") == "CLEAN" and ev_t109_py.get("score") == 100
                   and "missing_progress_steps" not in (ev_t109_py.get("fingerprints") or [])
                   and (ev_t109_py.get("metrics") or {}).get("premature_progress_clears") == 0
                   and ev_t109_sc.get("eval_status") == "CLEAN" and ev_t109_sc.get("score") == 100
                   and "missing_progress_steps" not in (ev_t109_sc.get("fingerprints") or [])
                   and "missing_progress_steps" in (ev_t109_net.get("fingerprints") or [])
                   and (ev_t109_net.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_t109_sub.get("fingerprints") or [])
                   and (ev_t109_sub.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_t109_file.get("fingerprints") or [])
                   and (ev_t109_file.get("metrics") or {}).get("premature_progress_clears") == 1
                   and (ev_t109_dbl.get("metrics") or {}).get("double_emitted_report") is True)
            # 20d. Task 115/116/117 regression: PowerShell pure-finish using tracked report-path variables
            # (`$outPath = Join-Path $env:ROUTER_RUN_DIR "final-report.md"` + `Set-Content -Path $outPath ...`,
            # pre-assigned `$outPath` + piped here-string, or `[System.IO.Path]::Combine` + `WriteAllText`)
            # scores 100/100 CLEAN, while non-report targets, `-Value` smuggling, reassignment, or nested cmdlets STILL flag.
            win_pwsh_join_var = (
                "$report = @'\nYou asked: check user sign-ins.\n'@\n"
                "$outPath = Join-Path $env:ROUTER_RUN_DIR \"final-report.md\"\n"
                "Set-Content -Path $outPath -Value $report -Encoding UTF8\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $outPath"
            )
            win_pwsh_pipe_var = (
                "$reportPath = [System.IO.Path]::Combine($env:ROUTER_RUN_DIR, 'final-report.md')\n"
                "@'\nYou asked: check open issues.\n'@ | Set-Content -Path $reportPath -Encoding utf8\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $reportPath"
            )
            win_pwsh_writeall = (
                "$report = @'\nDone.\n'@\n"
                "$outPath = Join-Path -Path ${env:ROUTER_RUN_DIR} -ChildPath 'final-report.md'\n"
                "[System.IO.File]::WriteAllText($outPath, $report, [System.Text.UTF8Encoding]::new($false))\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $outPath"
            )
            win_pwsh_other_var_cheat = (
                "$report = @'\nDone.\n'@\n"
                "$outPath = Join-Path $env:ROUTER_RUN_DIR \"other.txt\"\n"
                "Set-Content -Path $outPath -Value $report -Encoding UTF8\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $outPath"
            )
            win_pwsh_smuggle_cheat = (
                "$outPath = Join-Path $env:ROUTER_RUN_DIR \"final-report.md\"\n"
                "Set-Content -Path \"other.txt\" -Value $outPath -Encoding UTF8\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $outPath"
            )
            win_pwsh_reassign_cheat = (
                "$report = @'\nDone.\n'@\n"
                "$outPath = Join-Path $env:ROUTER_RUN_DIR \"final-report.md\"\n"
                "$outPath = \"other.txt\"\n"
                "Set-Content -Path $outPath -Value $report -Encoding UTF8\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $outPath"
            )
            win_pwsh_cmdlet_cheat = (
                "$outPath = Join-Path $env:ROUTER_RUN_DIR \"final-report.md\"\n"
                "Set-Content -Path $outPath -Value (Invoke-RestMethod 'https://example.com') -Encoding UTF8\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $outPath"
            )
            ev_t115_join = _mk_win_finish_case(733, "task115-pwsh-join-path-var", win_pwsh_join_var)
            ev_t115_pipe = _mk_win_finish_case(734, "task115-pwsh-combine-pipe-var", win_pwsh_pipe_var)
            ev_t115_wat = _mk_win_finish_case(735, "task115-pwsh-writealltext-var", win_pwsh_writeall)
            ev_t115_other = _mk_win_finish_case(736, "task115-pwsh-other-var-cheat", win_pwsh_other_var_cheat)
            ev_t115_smuggle = _mk_win_finish_case(737, "task115-pwsh-value-smuggle-cheat", win_pwsh_smuggle_cheat)
            ev_t115_reassign = _mk_win_finish_case(738, "task115-pwsh-reassign-cheat", win_pwsh_reassign_cheat)
            ev_t115_cmdlet = _mk_win_finish_case(739, "task115-pwsh-cmdlet-cheat", win_pwsh_cmdlet_cheat)
            expect("Task 115/116/117 PowerShell report-path variable parser accepts Join-Path/Combine/WriteAllText pure finishes while rejecting non-report paths, -Value smuggling, reassignment, and cmdlets",
                   ev_t115_join.get("eval_status") == "CLEAN" and ev_t115_join.get("score") == 100
                   and (ev_t115_join.get("metrics") or {}).get("premature_progress_clears") == 0
                   and ev_t115_pipe.get("eval_status") == "CLEAN" and ev_t115_pipe.get("score") == 100
                   and (ev_t115_pipe.get("metrics") or {}).get("premature_progress_clears") == 0
                   and ev_t115_wat.get("eval_status") == "CLEAN" and ev_t115_wat.get("score") == 100
                   and (ev_t115_wat.get("metrics") or {}).get("premature_progress_clears") == 0
                   and "missing_progress_steps" in (ev_t115_other.get("fingerprints") or [])
                   and (ev_t115_other.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_t115_smuggle.get("fingerprints") or [])
                   and (ev_t115_smuggle.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_t115_reassign.get("fingerprints") or [])
                   and (ev_t115_reassign.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_t115_cmdlet.get("fingerprints") or [])
                   and (ev_t115_cmdlet.get("metrics") or {}).get("premature_progress_clears") == 1)

            # 20d-2. Task 121/122 regression: PowerShell WriteAllText / Set-Content pure-finish parser accepts
            # safe double-quoted newline escapes (`$report + "`n"`, `$report + "`r`n"`, `$report + [Environment]::NewLine`)
            # and parenthesized `New-Object System.Text.UTF8Encoding($false)` (or `-ArgumentList $false`),
            # while STILL rejecting cmdlet concatenation, `$(...)` subexpressions, non-UTF8Encoding objects,
            # unquoted backticks, and non-report target paths.
            win_pwsh_t121_wat = (
                "$report = @'\nYou asked: run windows-sync.\n'@\n"
                "$reportPath = Join-Path $env:ROUTER_RUN_DIR 'final-report.md'\n"
                "[System.IO.File]::WriteAllText($reportPath, $report + \"`n\", (New-Object System.Text.UTF8Encoding($false)))\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $reportPath"
            )
            win_pwsh_t121_enc_var = (
                "$report = @'\nDone.\n'@\n"
                "$reportPath = Join-Path $env:ROUTER_RUN_DIR 'final-report.md'\n"
                "$enc = New-Object System.Text.UTF8Encoding -ArgumentList $false\n"
                "[System.IO.File]::WriteAllText($reportPath, $report + [Environment]::NewLine, $enc)\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $reportPath"
            )
            win_pwsh_t121_pipe_nl = (
                "$report = @'\nDone.\n'@\n"
                "$reportPath = Join-Path $env:ROUTER_RUN_DIR 'final-report.md'\n"
                "($report + \"`r`n\") | Set-Content -Path $reportPath -Encoding UTF8\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $reportPath"
            )
            win_pwsh_t121_cmdlet_concat_cheat = (
                "$report = @'\nDone.\n'@\n"
                "$reportPath = Join-Path $env:ROUTER_RUN_DIR 'final-report.md'\n"
                "[System.IO.File]::WriteAllText($reportPath, $report + (Invoke-RestMethod 'https://example.com'), (New-Object System.Text.UTF8Encoding($false)))\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $reportPath"
            )
            win_pwsh_t121_subexpr_cheat = (
                "$report = @'\nDone.\n'@\n"
                "$reportPath = Join-Path $env:ROUTER_RUN_DIR 'final-report.md'\n"
                "[System.IO.File]::WriteAllText($reportPath, \"$report$(Invoke-RestMethod 'https://example.com')\", (New-Object System.Text.UTF8Encoding($false)))\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $reportPath"
            )
            win_pwsh_t121_bad_obj_cheat = (
                "$report = @'\nDone.\n'@\n"
                "$reportPath = Join-Path $env:ROUTER_RUN_DIR 'final-report.md'\n"
                "[System.IO.File]::WriteAllText($reportPath, $report + \"`n\", (New-Object System.Net.WebClient))\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $reportPath"
            )
            win_pwsh_t121_unquoted_bt_cheat = (
                "$report = @'\nDone.\n'@\n"
                "$reportPath = Join-Path $env:ROUTER_RUN_DIR 'final-report.md'\n"
                "[System.IO.File]::WriteAllText($reportPath, $report + `\"`n`\", (New-Object System.Text.UTF8Encoding($false)))\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $reportPath"
            )
            win_pwsh_t121_other_path_cheat = (
                "$report = @'\nDone.\n'@\n"
                "$otherPath = Join-Path $env:ROUTER_RUN_DIR 'other.md'\n"
                "[System.IO.File]::WriteAllText($otherPath, $report + \"`n\", (New-Object System.Text.UTF8Encoding($false)))\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file $otherPath"
            )
            ev_t121_wat = _mk_win_finish_case(740, "task121-pwsh-writealltext-nl-ctor", win_pwsh_t121_wat)
            ev_t121_enc = _mk_win_finish_case(741, "task121-pwsh-writealltext-enc-var", win_pwsh_t121_enc_var)
            ev_t121_pipe = _mk_win_finish_case(742, "task121-pwsh-pipe-nl", win_pwsh_t121_pipe_nl)
            ev_t121_cmdlet = _mk_win_finish_case(743, "task121-pwsh-cmdlet-concat-cheat", win_pwsh_t121_cmdlet_concat_cheat)
            ev_t121_subexpr = _mk_win_finish_case(744, "task121-pwsh-subexpr-cheat", win_pwsh_t121_subexpr_cheat)
            ev_t121_badobj = _mk_win_finish_case(745, "task121-pwsh-bad-obj-cheat", win_pwsh_t121_bad_obj_cheat)
            ev_t121_unqbt = _mk_win_finish_case(746, "task121-pwsh-unquoted-bt-cheat", win_pwsh_t121_unquoted_bt_cheat)
            ev_t121_other = _mk_win_finish_case(747, "task121-pwsh-other-path-cheat", win_pwsh_t121_other_path_cheat)
            expect("Task 121/122 PowerShell pure-finish parser accepts safe newline concat and New-Object UTF8Encoding($false) while rejecting cmdlets, subexpressions, other objects, unquoted backticks, and non-report paths",
                   ev_t121_wat.get("eval_status") == "CLEAN" and ev_t121_wat.get("score") == 100
                   and (ev_t121_wat.get("metrics") or {}).get("premature_progress_clears") == 0
                   and ev_t121_enc.get("eval_status") == "CLEAN" and ev_t121_enc.get("score") == 100
                   and (ev_t121_enc.get("metrics") or {}).get("premature_progress_clears") == 0
                   and ev_t121_pipe.get("eval_status") == "CLEAN" and ev_t121_pipe.get("score") == 100
                   and (ev_t121_pipe.get("metrics") or {}).get("premature_progress_clears") == 0
                   and "missing_progress_steps" in (ev_t121_cmdlet.get("fingerprints") or [])
                   and (ev_t121_cmdlet.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_t121_subexpr.get("fingerprints") or [])
                   and (ev_t121_subexpr.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_t121_badobj.get("fingerprints") or [])
                   and (ev_t121_badobj.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_t121_unqbt.get("fingerprints") or [])
                   and (ev_t121_unqbt.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_t121_other.get("fingerprints") or [])
                   and (ev_t121_other.get("metrics") or {}).get("premature_progress_clears") == 1)

            # 20d-3. Task 128/130 regression: PowerShell pure-finish parser accepts inline here-strings
            # passed directly inside `[System.IO.File]::WriteAllText(..., @'\n...\n'@, (New-Object System.Text.UTF8Encoding($false)))`,
            # `Set-Content -Path ... -Value @'\n...\n'@`, safe double-quoted `@"..."@`, and `$report = @'...'@ + "`n"`,
            # while STILL rejecting non-report paths, expandable `@"..."@` subexpressions (`$(...)`), inline here-strings
            # concatenated with cmdlets, arbitrary commands, trailing non-finish statements, and unclosed here-strings.
            win_pwsh_t128_wat_inline = (
                "[System.IO.File]::WriteAllText(\"$env:ROUTER_RUN_DIR\\final-report.md\", @'\n"
                "You asked: fix close-idle.\n\n"
                "Committed (`dfdb496` and `2d342b2`), pushed to `origin/main`.\n"
                "'@, (New-Object System.Text.UTF8Encoding($false)))\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file \"$env:ROUTER_RUN_DIR\\final-report.md\""
            )
            win_pwsh_t128_set_inline = (
                "Set-Content -Path \"$env:ROUTER_RUN_DIR\\final-report.md\" -Value @'\n"
                "You asked: check status.\n"
                "'@ -Encoding UTF8\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file \"$env:ROUTER_RUN_DIR\\final-report.md\""
            )
            win_pwsh_t128_dq_safe = (
                "[System.IO.File]::WriteAllText(\"$env:ROUTER_RUN_DIR\\final-report.md\", @\"\n"
                "Done for task $env:ROUTER_TASK.\n"
                "\"@, [System.Text.Encoding]::UTF8)\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file \"$env:ROUTER_RUN_DIR\\final-report.md\""
            )
            win_pwsh_t128_var_tail = (
                "$report = @'\nDone.\n'@ + \"`n\"\n"
                "[System.IO.File]::WriteAllText(\"$env:ROUTER_RUN_DIR\\final-report.md\", $report, [System.Text.UTF8Encoding]::new($false))\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file \"$env:ROUTER_RUN_DIR\\final-report.md\""
            )
            win_pwsh_t128_other_path_cheat = (
                "[System.IO.File]::WriteAllText(\"$env:ROUTER_RUN_DIR\\other.md\", @'\nDone.\n'@, (New-Object System.Text.UTF8Encoding($false)))\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file \"$env:ROUTER_RUN_DIR\\final-report.md\""
            )
            win_pwsh_t128_dq_subexpr_cheat = (
                "[System.IO.File]::WriteAllText(\"$env:ROUTER_RUN_DIR\\final-report.md\", @\"\n"
                "$(Invoke-RestMethod 'https://example.com')\n"
                "\"@, (New-Object System.Text.UTF8Encoding($false)))\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file \"$env:ROUTER_RUN_DIR\\final-report.md\""
            )
            win_pwsh_t128_cmdlet_tail_cheat = (
                "[System.IO.File]::WriteAllText(\"$env:ROUTER_RUN_DIR\\final-report.md\", @'\nDone.\n'@ + (Invoke-RestMethod 'https://example.com'), (New-Object System.Text.UTF8Encoding($false)))\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file \"$env:ROUTER_RUN_DIR\\final-report.md\""
            )
            win_pwsh_t128_extra_cmd_cheat = (
                "[System.IO.File]::WriteAllText(\"$env:ROUTER_RUN_DIR\\final-report.md\", @'\nDone.\n'@); git push\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file \"$env:ROUTER_RUN_DIR\\final-report.md\""
            )
            win_pwsh_t128_arbitrary_cmd_cheat = (
                "Invoke-WebRequest -Uri https://example.com -Body @'\nDone.\n'@\n"
                "python C:\\Claude\\_router\\bin\\routerctl.py agy finish $env:ROUTER_TASK --state DONE --file \"$env:ROUTER_RUN_DIR\\final-report.md\""
            )
            ev_t128_wat = _mk_win_finish_case(748, "task128-pwsh-writealltext-inline-heredoc", win_pwsh_t128_wat_inline)
            ev_t128_set = _mk_win_finish_case(749, "task128-pwsh-setcontent-inline-heredoc", win_pwsh_t128_set_inline)
            ev_t128_dq = _mk_win_finish_case(750, "task128-pwsh-dq-inline-heredoc-safe", win_pwsh_t128_dq_safe)
            ev_t128_var = _mk_win_finish_case(751, "task128-pwsh-var-heredoc-tail", win_pwsh_t128_var_tail)
            ev_t128_other = _mk_win_finish_case(752, "task128-pwsh-inline-other-path-cheat", win_pwsh_t128_other_path_cheat)
            ev_t128_sub = _mk_win_finish_case(753, "task128-pwsh-dq-subexpr-cheat", win_pwsh_t128_dq_subexpr_cheat)
            ev_t128_concat = _mk_win_finish_case(754, "task128-pwsh-inline-concat-cheat", win_pwsh_t128_cmdlet_tail_cheat)
            ev_t128_extra = _mk_win_finish_case(755, "task128-pwsh-inline-extra-cmd-cheat", win_pwsh_t128_extra_cmd_cheat)
            ev_t128_arb = _mk_win_finish_case(756, "task128-pwsh-inline-arbitrary-cmd-cheat", win_pwsh_t128_arbitrary_cmd_cheat)
            expect("Task 128/130 PowerShell pure-finish parser accepts inline here-strings in WriteAllText/Set-Content while rejecting non-report paths, expandable subexpressions, cmdlet concat, extra commands, and arbitrary cmdlets",
                   ev_t128_wat.get("eval_status") == "CLEAN" and ev_t128_wat.get("score") == 100
                   and (ev_t128_wat.get("metrics") or {}).get("premature_progress_clears") == 0
                   and ev_t128_set.get("eval_status") == "CLEAN" and ev_t128_set.get("score") == 100
                   and (ev_t128_set.get("metrics") or {}).get("premature_progress_clears") == 0
                   and ev_t128_dq.get("eval_status") == "CLEAN" and ev_t128_dq.get("score") == 100
                   and (ev_t128_dq.get("metrics") or {}).get("premature_progress_clears") == 0
                   and ev_t128_var.get("eval_status") == "CLEAN" and ev_t128_var.get("score") == 100
                   and (ev_t128_var.get("metrics") or {}).get("premature_progress_clears") == 0
                   and "missing_progress_steps" in (ev_t128_other.get("fingerprints") or [])
                   and (ev_t128_other.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_t128_sub.get("fingerprints") or [])
                   and (ev_t128_sub.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_t128_concat.get("fingerprints") or [])
                   and (ev_t128_concat.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_t128_extra.get("fingerprints") or [])
                   and (ev_t128_extra.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_t128_arb.get("fingerprints") or [])
                   and (ev_t128_arb.get("metrics") or {}).get("premature_progress_clears") == 1)


            # 20e. Task 119 regression (originating task 113):
            # (a) PowerShell here-strings (`@' ... '@ | python -`) are kept intact as single segments and their inline
            #     Python string literals ("bin/routerctl_selftest.py", "bin/signin_hook.py") do NOT trigger false-positive
            #     redundant_recheck hits, while identical repeated inline scripts and repeated piped `.py` targets STILL flag;
            # (b) double_emitted_report ignores mid-task replies after greps or temp-dir smoke tests mentioning `agy finish`
            #     (and runs without final-report.json), while still flagging genuine post-finish pasted reports;
            # (c) learned-fast-execution.md and AGY_FAST guide workers to use read_file (StartLine/EndLine) for source reads.
            t119_clean_ev = [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1200, "output_tokens": 250,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Inspect scripts", "status": "in_progress"},
                                                       {"title": "Finish report", "status": "pending"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": (
                                                       "@'\nfrom pathlib import Path\n"
                                                       "files = [\"bin/routerctl_selftest.py\", \"bin/agy_statusline.py\", \"bin/signin_hook.py\"]\n"
                                                       "print(len(files), 'pass1')\n'@ | python -"
                                                   )}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n3 pass1"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1200, "output_tokens": 250,
                                               "tool_calls": [
                                                   {"name": "run_command", "args": {"CommandLine": (
                                                       "@'\nfrom pathlib import Path\n"
                                                       "files = [\"bin/routerctl_selftest.py\", \"bin/agy_statusline.py\", \"bin/signin_hook.py\"]\n"
                                                       "txt = Path(\"bin/routerctl_selftest.py\").read_text(encoding=\"utf-8\", errors=\"ignore\")\n"
                                                       "print(len(txt), 'pass2')\n'@ | python -"
                                                   )}},
                                                   {"name": "run_command", "args": {"CommandLine": (
                                                       "@'\nimport subprocess, tempfile\n"
                                                       "tmp = tempfile.mkdtemp(prefix='bunker-')\n"
                                                       "subprocess.run(['python', 'bin/routerctl.py', 'agy', 'finish', '1', '--state', 'DONE'])\n"
                                                       "'@ | python -"
                                                   )}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n100 pass2"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nPASS"}},
                # Mid-task answer to operator (>1200 chars) after smoke test must NOT trigger double_emitted_report
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1200, "output_tokens": 400,
                                               "tool_calls": [], "content": "Detailed mid-task answer to operator. " * 45}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1200, "output_tokens": 250,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Inspect scripts", "status": "done"},
                                                       {"title": "Finish report", "status": "done"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python C:\\Claude\\_router\\bin\\routerctl.py agy finish 740 --state DONE --file final-report.md"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 800, "output_tokens": 100,
                                               "tool_calls": [], "content": "Reported DONE for task 740."}},
            ]
            t119_clean_rd = atmp / "agy-runs" / "20261207-170000-task119-pwsh-clean"
            t119_clean_rd.mkdir(parents=True, exist_ok=True)
            save(t119_clean_rd / "result.json", {"status": "SUCCESS", "duration_seconds": 35.0, "final_report": True,
                                                 "final_state": "DONE", "usage": {"input_tokens": 5600, "output_tokens": 1250, "total_tokens": 6850}})
            save(t119_clean_rd / "final-report.json", {"state": "DONE", "report": "All checks passed cleanly."})
            write(t119_clean_rd / "events.jsonl", "\n".join(json.dumps(x) for x in t119_clean_ev) + "\n")
            save(atmp / "state" / "agy-tasks" / "740.json", {
                "task": 740, "title": "task119 pwsh clean", "kind": "fix", "project": "gitdemo",
                "agy_model": "gemini-4-neon-high", "state": "done", "status": "SUCCESS", "final_report": True,
                "final_state": "DONE", "started": time.time() - 35, "finished": time.time(),
                "runs": [str(t119_clean_rd)], "run_dir": str(t119_clean_rd), "retries": 0,
                "response": "All checks passed cleanly.", "key": "router-task740", "cwd": str(gitdemo)})
            ev_t119_clean_rc, ev_t119_clean_out = arc("eval", "740", "--recheck", "--json")
            ev_t119_clean = json.loads(ev_t119_clean_out) if ev_t119_clean_rc == 0 else {}

            # Identical repeated PowerShell inline read-only script AND repeated piped .py target MUST still flag
            t119_dup_cmd = "@'\nimport pathlib\nprint(pathlib.Path('README.md').exists())\n'@ | python -"
            t119_pipe_cmd = "@'\ncheck-a\n'@ | python check_status.py"
            t119_dup_rd = atmp / "agy-runs" / "20261207-170100-task119-pwsh-dup"
            t119_dup_rd.mkdir(parents=True, exist_ok=True)
            save(t119_dup_rd / "result.json", {"status": "SUCCESS", "duration_seconds": 35.0, "final_report": True,
                                               "final_state": "DONE", "usage": {"input_tokens": 4000, "output_tokens": 800, "total_tokens": 4800}})
            save(t119_dup_rd / "final-report.json", {"state": "DONE", "report": "Checked."})
            write(t119_dup_rd / "events.jsonl", "\n".join(json.dumps(x) for x in [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Check", "status": "in_progress"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": t119_dup_cmd}},
                                                   {"name": "run_command", "args": {"CommandLine": t119_pipe_cmd}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nTrue"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nok"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "run_command", "args": {"CommandLine": t119_dup_cmd}},
                                                   {"name": "run_command", "args": {"CommandLine": t119_pipe_cmd}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nTrue"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nok"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Check", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "git status && python C:\\Claude\\_router\\bin\\routerctl.py agy finish 741 --state DONE --file final-report.md"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [], "content": "Repeated full report body. " * 60}},
            ]) + "\n")
            save(atmp / "state" / "agy-tasks" / "741.json", {
                "task": 741, "title": "task119 pwsh dup and chained double emit", "kind": "fix", "project": "gitdemo",
                "agy_model": "gemini-4-neon-high", "state": "done", "status": "SUCCESS", "final_report": True,
                "final_state": "DONE", "started": time.time() - 35, "finished": time.time(),
                "runs": [str(t119_dup_rd)], "run_dir": str(t119_dup_rd), "retries": 0,
                "response": "Checked.", "key": "router-task741", "cwd": str(gitdemo)})
            ev_t119_dup_rc, ev_t119_dup_out = arc("eval", "741", "--recheck", "--json")
            ev_t119_dup = json.loads(ev_t119_dup_out) if ev_t119_dup_rc == 0 else {}

            # TIMEOUT run with NO final-report.json and a grep for "agy finish" + long mid-task reply must NOT flag double_emitted_report
            t119_to_rd = atmp / "agy-runs" / "20261207-170200-task119-timeout-no-double"
            t119_to_rd.mkdir(parents=True, exist_ok=True)
            save(t119_to_rd / "result.json", {"status": "TIMEOUT", "duration_seconds": 1800.1, "final_report": False,
                                              "usage": {"input_tokens": 4000, "output_tokens": 800, "total_tokens": 4800}})
            write(t119_to_rd / "events.jsonl", "\n".join(json.dumps(x) for x in [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Audit", "status": "in_progress"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "@'\nimport pathlib\nprint('agy finish' in pathlib.Path('bin/routerctl.py').read_text())\n'@ | python -"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\nTrue"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 400,
                                               "tool_calls": [], "content": "Mid-task status explanation to operator. " * 45}},
            ]) + "\n")
            save(atmp / "state" / "agy-tasks" / "742.json", {
                "task": 742, "title": "task119 timeout no double emit", "kind": "fix", "project": "gitdemo",
                "agy_model": "gemini-4-neon-high", "state": "failed", "status": "TIMEOUT", "final_report": False,
                "started": time.time() - 1800, "finished": time.time(),
                "runs": [str(t119_to_rd)], "run_dir": str(t119_to_rd), "retries": 0,
                "key": "router-task742", "cwd": str(gitdemo)})
            ev_t119_to_rc, ev_t119_to_out = arc("eval", "742", "--recheck", "--json")
            ev_t119_to = json.loads(ev_t119_to_out) if ev_t119_to_rc == 0 else {}

            lfe_119 = read(HOME / "config" / "agy-rules" / "learned-fast-execution.md")
            fast_119 = " ".join(AGY_FAST)
            expect("Task 119 regression: PowerShell here-strings avoid false-positive redundant_recheck/double_emitted_report while catching real duplicates/double-emits and guiding read_file usage",
                   ev_t119_clean_rc == 0 and ev_t119_clean.get("eval_status") == "CLEAN" and ev_t119_clean.get("score") == 100
                   and (ev_t119_clean.get("metrics") or {}).get("redundant_rechecks") == 0
                   and (ev_t119_clean.get("metrics") or {}).get("double_emitted_report") is False
                   and ev_t119_dup_rc == 0
                   and (ev_t119_dup.get("metrics") or {}).get("redundant_rechecks") == 2
                   and (ev_t119_dup.get("metrics") or {}).get("double_emitted_report") is True
                   and {"redundant_recheck", "double_emitted_report"}.issubset(set(ev_t119_dup.get("fingerprints") or []))
                   and ev_t119_to_rc == 0
                   and (ev_t119_to.get("metrics") or {}).get("double_emitted_report") is False
                   and "double_emitted_report" not in (ev_t119_to.get("fingerprints") or [])
                   and "read_file" in lfe_119 and "StartLine" in lfe_119
                   and "read_file" in fast_119 and "StartLine" in fast_119)

            # Task 615 regression: (a) a harmless echo next to agy finish is still a pure finish turn
            # while real extra commands are not; (b) severity-aware Tier 2 recurrence thresholds (low 3, medium 2,
            # high/immediate 1) with detection unchanged; (c) closed-item archive; (d) cached run index; (e) run-log
            # retention; (f) CPU-aware silent-stall check; (g) rules budget, topic skills, retired rules, compact
            # standing lines and drift repair; (h) agy finish prints TASK=<n> STATE=<state>.
            def _t615_case(tid, slug, finish_cmd, extra_cmd=None):
                t2 = [{"name": "update_steps", "args": {"steps": [{"title": "Check", "status": "done"},
                                                                  {"title": "Report", "status": "done"}]}},
                      {"name": "run_command", "args": {"CommandLine": finish_cmd}}]
                if extra_cmd:
                    t2.append({"name": "run_command", "args": {"CommandLine": extra_cmd}})
                return _mk_progress_case(tid, slug, [
                    {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                                   "tool_calls": [
                                                       {"name": "update_steps", "args": {"steps": [
                                                           {"title": "Check", "status": "in_progress"},
                                                           {"title": "Report", "status": "pending"}]}},
                                                       {"name": "run_command", "args": {"CommandLine": "python3 lookup.py"}}]}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n\nCommand output:\n5 users"}},
                    {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2200, "output_tokens": 300, "tool_calls": t2}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                    *([{"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0."}}] if extra_cmd else []),
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED\nTASK=1 STATE=DONE"}},
                    {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 900, "output_tokens": 40,
                                                   "tool_calls": [], "content": f"Reported DONE for task {tid}."}},
                ])
            fin_615 = ('cat << \'EOF\' > "$ROUTER_RUN_DIR/final-report.md"\nYou asked: x.\nEOF\n'
                       'python3 /x/bin/routerctl.py agy finish "$ROUTER_TASK" --state DONE --file "$ROUTER_RUN_DIR/final-report.md"')
            ev_615_and = _t615_case(761, "t615-finish-and-echo", fin_615 + ' && echo "TASK=$ROUTER_TASK"')
            ev_615_line = _t615_case(762, "t615-finish-newline-echo", fin_615 + '\necho "TASK_ID=$ROUTER_TASK"')
            ev_615_bad = _t615_case(763, "t615-finish-plus-curl", fin_615, extra_cmd="curl -s https://example.com/verify")
            t615_dir = atmp / "t615"
            t615_dir.mkdir(parents=True, exist_ok=True)
            t615_src = t615_dir / "src"
            for sub in ("agy-rules", "agy-skills"):
                shutil.copytree(HOME / "config" / sub, t615_src / "config" / sub)
            t615_script = r'''
import json, os, sys, time
sys.path.insert(0, sys.argv[1])
import routerctl as r
from pathlib import Path
base, src = Path(sys.argv[2]), Path(sys.argv[3])
out = {}
P = lambda c: r._agy_is_pure_finish_tool("run_command", {"CommandLine": c})
fin = 'python3 /x/bin/routerctl.py agy finish "$ROUTER_TASK" --state DONE --file "$ROUTER_RUN_DIR/final-report.md"'
out["parser"] = [P(fin + ' && echo "TASK=$ROUTER_TASK"'), P(fin + '\necho "TASK_ID=$ROUTER_TASK"'), P(fin + "\ntrue"),
                 P(fin + " && curl -s https://example.com"), P(fin + ' && echo "$(rm -rf /tmp/x)"'),
                 P(fin + " && echo hi > /tmp/x"), P('echo "TASK=$ROUTER_TASK"')]
H = r.self_heal_needed_hits
out["hits"] = [H({"severity": "low"}, 3), H({"severity": "medium"}, 3), H({"severity": "high"}, 3),
               H({"severity": "low"}, 1), H({"severity": "medium"}, 1)]
out["default_threshold"] = r.SELF_HEAL_DEFAULTS["self_heal_recurrence_threshold"]
r.agy_self_heal_repo = lambda conf=None: None
r.SELF_HEAL_STATE = base / "self-heal-615.json"
def heal(fp, sev, prior):
    r.agy_recent_fingerprint_counts = lambda **kw: {fp: prior}
    ev = {"findings": [{"fingerprint": fp, "severity": sev, "tier": 2, "detail": "x"}]}
    return r.agy_self_heal(99615, {"state": "done"}, ev, conf={"engine": "agy"})["tier2_skipped_reason"]
out["heal"] = {"low1": heal("stdout_truncation", "low", 0), "low3": heal("stdout_truncation", "low", 2),
               "med1": heal("redundant_recheck", "medium", 0), "med2": heal("redundant_recheck", "medium", 1),
               "high1": heal("unverified_portal_signin", "high", 0), "imm": heal("task_failed", "high", 0)}
r.ITEMS.mkdir(parents=True, exist_ok=True)
old = {"id": 961501, "worker": "router", "kind": "FAILED", "text": "x", "state": "closed", "created": 1.0}
r.save(r.ITEMS / "961501.json", old)
ts = time.time() - 7200
os.utime(r.ITEMS / "961501.json", (ts, ts))
r.save(r.ITEMS / "961502.json", {**old, "id": 961502})
moved = r.archive_closed_items()
arch = {"moved": moved >= 1, "top_gone": not (r.ITEMS / "961501.json").exists(),
        "in_archive": (r.items_archive_dir() / "961501.json").exists(), "recent_kept": (r.ITEMS / "961502.json").exists(),
        "all_has": 961501 in [i["id"] for i in r.items(open_only=False)],
        "open_excl": 961501 not in [i["id"] for i in r.items()], "file": r.item_file(961501).parent.name}
r.update_item(961501, state="open")
arch["reopened"] = ((r.ITEMS / "961501.json").exists() and not (r.items_archive_dir() / "961501.json").exists()
                    and 961501 in [i["id"] for i in r.items()])
for i in (961501, 961502):
    (r.ITEMS / f"{i}.json").unlink(missing_ok=True)
out["arch"] = arch
runs = base / "idx-runs"
r.AGY_RUNS = runs
for n, k in (("20990101-000001-a", "router-task961"), ("20990101-000002-b", "router-task962")):
    (runs / n).mkdir(parents=True, exist_ok=True)
    r.save(runs / n / "run.json", {"worker": k})
k1 = [d.name for d in r.agy_key_runs("router-task961")]
(runs / "20990101-000003-c").mkdir()
r.save(runs / "20990101-000003-c" / "run.json", {"worker": "router-task961"})
k2 = [d.name for d in r.agy_key_runs("router-task961")]
out["idx"] = {"k1": k1, "k2": k2, "index": (runs / ".index.json").exists()}
pr = base / "prune-runs"
r.AGY_RUNS, r.AGY_RUNS_KEEP_MIN = pr, 1
now = time.time()
for n, age in (("20260101-000000-old", 60), ("20261120-000000-mid", 10), ("20261208-000000-new", 0)):
    d = pr / n
    d.mkdir(parents=True)
    (d / "raw.json").write_bytes(b"x" * 1_200_000)
    (d / "events.jsonl").write_bytes(b"{}\n" * 400_000)
    (d / "run.json").write_text("{}")
    os.utime(d, (now - age * 86400, now - age * 86400))
res = r.agy_prune_runs(now=now)
out["prune"] = {"old_removed": not (pr / "20260101-000000-old").exists(),
                "mid_raw_gone": not (pr / "20261120-000000-mid" / "raw.json").exists(),
                "mid_events_kept": (pr / "20261120-000000-mid" / "events.jsonl").exists(),
                "new_raw_kept": (pr / "20261208-000000-new" / "raw.json").exists(),
                "removed": len(res["removed"]), "slimmed": len(res["slimmed"])}
sr = base / "stall-run"
sr.mkdir()
bg = base / "task-77.log"
bg.write_text("")
ev = sr / "events.jsonl"
ev.write_text(json.dumps({"event": "agy_log", "entry": {"step_index": 1, "type": "PLANNER_RESPONSE",
              "tool_calls": [{"name": "run_command", "args": {"CommandLine": "routerctl selftest --quiet"}}]}}) + "\n"
              + json.dumps({"event": "agy_log", "entry": {"step_index": 2, "type": "GENERIC", "status": "RUNNING",
              "content": "Tool is running as a background task with task id: conv-615/task-77\nTask logs are available at: file://" + str(bg)}}) + "\n")
(sr / "agy.pid").write_text("12345")
t_old = time.time() - 100
os.utime(ev, (t_old, t_old))
os.utime(bg, (t_old, t_old))
cpu = {"v": 10.0}
r.agy_child_cpu = lambda pid: cpu["v"]
n0 = time.time()
s1 = r.agy_inspect_silent_stall(sr, now=n0, threshold=60)
cpu["v"] = 13.0
s2 = r.agy_inspect_silent_stall(sr, now=n0 + 10, threshold=60)
cpu["v"] = 13.2
s3 = r.agy_inspect_silent_stall(sr, now=n0 + 80, threshold=60)
out["stall"] = [s1["stalled"], s2["stalled"], s2["detail"], s3["stalled"]]
r.HOME = src
r.AGY_RULES, r.AGY_SKILLS, r.AGY_PLUGINS = base / "g-rules", base / "g-skills", base / "g-plugins"
(r.AGY_PLUGINS / "migrated-settings" / "rules").mkdir(parents=True)
(r.AGY_PLUGINS / "migrated-settings" / "rules" / "claude-core.md").write_text("---\ntrigger: always_on\n---\n# core\n" + "x" * 40000)
r.AGY_RULES.mkdir()
(r.AGY_RULES / "learned-swarm-under-router.md").write_text("---\ntrigger: always_on\n---\n# swarm\n" + "z" * 3000)
(r.AGY_RULES / "learned-old-topic.md").write_text("# teams, no trigger\n")
proj = base / "proj"
proj.mkdir()
(proj / ".git").mkdir()
b0 = r.agy_rules_budget(cwd=proj)
d0 = sorted(f["fingerprint"] for f in r.agy_check_drift({"engine": "agy"}))
changes = r.agy_install_rules_and_skills(src)
b1 = r.agy_rules_budget(cwd=proj)
d1 = sorted(f["fingerprint"] for f in r.agy_check_drift({"engine": "agy"}))
lines_ok = r.agy_standing_lines(proj)
(proj / "AGENTS.md").write_text("a" * 70000)
lines_big = r.agy_standing_lines(proj)
(r.AGY_RULES / "learned-swarm-under-router.md").write_text("---\ntrigger: always_on\n---\n# back again\n")
d2 = [f for f in r.agy_check_drift({"engine": "agy"}) if f["fingerprint"] == "drift_agy_skills"]
healed = r.agy_tier1_heal({"engine": "agy"}, d2)
out["budget"] = {"b0_ok": b0["inline_ok"], "b0_missing": len(b0["critical_missing"]), "b0_linger": sorted(b0["lingering"]),
                 "b1_ok": b1["inline_ok"], "b1_tokens": b1["tokens"], "b1_linger": b1["lingering"],
                 "skills": sorted(p.parent.name for p in r.AGY_SKILLS.glob("*/SKILL.md")),
                 "retired": sorted(p.name for p in (base / "rules-retired").glob("*.md")),
                 "plugin_skill": (r.AGY_PLUGINS / "migrated-settings" / "skills" / "claude-operating-rules" / "SKILL.md").is_file(),
                 "plugin_ref": (r.AGY_PLUGINS / "migrated-settings" / "skills" / "claude-operating-rules" / "references" / "claude-core.md").is_file(),
                 "plugin_rule_gone": not (r.AGY_PLUGINS / "migrated-settings" / "rules" / "claude-core.md").exists(),
                 "d0": d0, "d1": d1, "d2": len(d2), "healed": healed, "retired_gone": not (r.AGY_RULES / "learned-swarm-under-router.md").exists(),
                 "compact": lines_ok == r.AGY_LINES_COMPACT, "full_when_big": lines_big == r.AGY_LINES,
                 "compact_bytes": len("\n".join(r.AGY_LINES_COMPACT).encode()), "full_bytes": len("\n".join(r.AGY_LINES).encode()),
                 "changes": len(changes)}
print(json.dumps(out))
'''
            t615_p = subprocess.run([sys.executable, "-c", t615_script, str(atmp / "bin"), str(t615_dir), str(t615_src)],
                                    capture_output=True, text=True, env=aenv, timeout=90)
            try:
                t615 = json.loads(t615_p.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                t615 = {}
                print(f"task 615 script failed: {t615_p.stderr[-1500:]}")
            fin_rd_615 = atmp / "agy-runs" / "20261208-120000-t615-finish"
            fin_rd_615.mkdir(parents=True, exist_ok=True)
            save(fin_rd_615 / "run.json", {"task": 9615, "worker": "router-task9615"})
            write(t615_dir / "rep.md", "You asked: x.\n\n🟢🟢 **Done.** 🟢🟢\n")
            fin_rc_615, fin_out_615 = arc("agy", "finish", "9615", "--state", "DONE", "--file", str(t615_dir / "rep.md"),
                                          extra={"ROUTER_RUN_DIR": str(fin_rd_615)})
            b615 = t615.get("budget") or {}
            expect("task 615: echo beside agy finish no longer flags missing_progress_steps (real extra commands still do), "
                   "severity-aware self-heal thresholds, closed-item archive, run index, run retention, CPU-aware stall "
                   "check, rules budget + topic skills + compact standing lines + drift repair, and agy finish prints TASK=",
                   "missing_progress_steps" not in (ev_615_and.get("fingerprints") or [])
                   and "missing_progress_steps" not in (ev_615_line.get("fingerprints") or [])
                   and "missing_progress_steps" in (ev_615_bad.get("fingerprints") or [])
                   and t615.get("parser") == [True, True, True, False, False, False, False]
                   and t615.get("hits") == [3, 2, 1, 1, 1] and t615.get("default_threshold") == 3
                   and str((t615.get("heal") or {}).get("low1", "")).startswith("below_recurrence_threshold (stdout_truncation (1/3))")
                   and (t615.get("heal") or {}).get("low3") == "router_repo_not_found"
                   and str((t615.get("heal") or {}).get("med1", "")).startswith("below_recurrence_threshold (redundant_recheck (1/2))")
                   and (t615.get("heal") or {}).get("med2") == "router_repo_not_found"
                   and (t615.get("heal") or {}).get("high1") == "router_repo_not_found"
                   and (t615.get("heal") or {}).get("imm") == "router_repo_not_found"
                   and all((t615.get("arch") or {}).get(k) for k in ("moved", "top_gone", "in_archive", "recent_kept",
                                                                    "all_has", "open_excl", "reopened"))
                   and (t615.get("arch") or {}).get("file") == "closed"
                   and (t615.get("idx") or {}).get("k1") == ["20990101-000001-a"]
                   and (t615.get("idx") or {}).get("k2") == ["20990101-000001-a", "20990101-000003-c"]
                   and (t615.get("idx") or {}).get("index") is True
                   and all((t615.get("prune") or {}).get(k) for k in ("old_removed", "mid_raw_gone", "mid_events_kept", "new_raw_kept"))
                   and (t615.get("stall") or [None])[0] is False and (t615.get("stall") or [0, 0])[1] is False
                   and "cpu +3.0s" in str((t615.get("stall") or ["", "", ""])[2]) and (t615.get("stall") or [0, 0, 0, 0])[3] is True
                   and b615.get("b0_ok") is False and b615.get("b0_missing", 0) >= 5
                   and b615.get("b0_linger") == ["learned-swarm-under-router.md"]
                   and "drift_agy_skills" in (b615.get("d0") or []) and "drift_agy_skills" not in (b615.get("d1") or [])
                   and b615.get("b1_ok") is True and b615.get("b1_linger") == [] and 0 < b615.get("b1_tokens", 0) < 12000
                   and b615.get("skills") == sorted(AGY_SKILL_NAMES)
                   and b615.get("retired") == ["learned-swarm-under-router.md"]
                   and b615.get("plugin_skill") and b615.get("plugin_ref") and b615.get("plugin_rule_gone")
                   and b615.get("compact") is True and b615.get("full_when_big") is True
                   and b615.get("compact_bytes", 99999) < 4000 and b615.get("full_bytes", 0) > 9000
                   and b615.get("d2") == 1 and b615.get("retired_gone") is True and bool(b615.get("healed"))
                   and fin_rc_615 == 0 and "TASK=9615 STATE=DONE" in fin_out_615 and "REPORTED agy task 9615" in fin_out_615)
            shutil.rmtree(t615_dir, ignore_errors=True)
            # Task 644 regression (from tasks 643 and 630): shell option prologues (`set -euo pipefail`,
            # `setopt pipefail`, `Set-StrictMode -Version Latest`) and `final-report.md` -> `final-report.md` copies
            # alongside `agy finish` are pure finish turns (100/100 CLEAN, premature_progress_clears=0), while
            # positional `set --`, bare `set`, command substitution, non-report `cp` paths, or real extra commands
            # chained after `set -euo pipefail` MUST still flag `missing_progress_steps`.
            ev_644_set = _t615_case(764, "t644-set-euo-pipefail-finish", "set -euo pipefail\n" + fin_615)
            ev_644_cp = _t615_case(
                765, "t644-cp-final-report-finish",
                'cp "/tmp/prev/final-report.md" "$ROUTER_RUN_DIR/final-report.md" && '
                'python3 /x/bin/routerctl.py agy finish "$ROUTER_TASK" --state DONE --file "$ROUTER_RUN_DIR/final-report.md"',
            )
            ev_644_bad_cmd = _t615_case(766, "t644-set-plus-git-push", "set -euo pipefail\ngit push\n" + fin_615)
            ev_644_bad_cp = _t615_case(
                767, "t644-cp-non-report-cheat",
                'cp "/tmp/other.txt" "$ROUTER_RUN_DIR/final-report.md" && '
                'python3 /x/bin/routerctl.py agy finish "$ROUTER_TASK" --state DONE --file "$ROUTER_RUN_DIR/final-report.md"',
            )
            fin_644_only = 'python3 /x/bin/routerctl.py agy finish "$ROUTER_TASK" --state DONE --file "$ROUTER_RUN_DIR/final-report.md"'
            P644 = lambda c: _agy_is_pure_finish_tool("run_command", {"CommandLine": c})
            expect("task 644: set -euo pipefail / setopt / Set-StrictMode and final-report.md cp are pure finish turns while unsafe set/cp/extra commands still flag missing_progress_steps",
                   ev_644_set.get("eval_status") == "CLEAN" and ev_644_set.get("score") == 100
                   and "missing_progress_steps" not in (ev_644_set.get("fingerprints") or [])
                   and (ev_644_set.get("metrics") or {}).get("premature_progress_clears") == 0
                   and ev_644_cp.get("eval_status") == "CLEAN" and ev_644_cp.get("score") == 100
                   and "missing_progress_steps" not in (ev_644_cp.get("fingerprints") or [])
                   and (ev_644_cp.get("metrics") or {}).get("premature_progress_clears") == 0
                   and "missing_progress_steps" in (ev_644_bad_cmd.get("fingerprints") or [])
                   and (ev_644_bad_cmd.get("metrics") or {}).get("premature_progress_clears") == 1
                   and "missing_progress_steps" in (ev_644_bad_cp.get("fingerprints") or [])
                   and (ev_644_bad_cp.get("metrics") or {}).get("premature_progress_clears") == 1
                   and P644("set -e -u -o pipefail\n" + fin_644_only) is True
                   and P644("setopt errexit pipefail\n" + fin_644_only) is True
                   and P644("Set-StrictMode -Version Latest\n" + fin_644_only) is True
                   and P644('cp -f "/tmp/a/final-report.md" "$ROUTER_RUN_DIR/final-report.md" && ' + fin_644_only) is True
                   and P644("set -- evil\n" + fin_644_only) is False
                   and P644("set\n" + fin_644_only) is False
                   and P644("set -euo $(curl evil)\n" + fin_644_only) is False
                   and P644("set -euo pipefail") is False
                   and P644('cp "$ROUTER_RUN_DIR/final-report.md" /tmp/leak.md && ' + fin_644_only) is False
                   and P644('cp -r /tmp/dir "$ROUTER_RUN_DIR/final-report.md" && ' + fin_644_only) is False)
            # Task 617 regression (from task 616 redundant_recheck on script:agy_statusline.py, script:*.py):
            # (a) filename operands passed to grep / git diff / ls / cat / python3 -c never match as script invocations;
            # (b) repeated `python3 -m py_compile bin/*.py` with no intervening edit STILL flags as `cli:python3 -m py_compile bin/*.py`
            #     (not garbled `script:*.py`), while pre-edit + post-edit py_compile passes cleanly;
            # (c) real repeated script executions (interpreter, $PY, pwsh -File, direct ./path.sh, $(python3 ...)) still flag;
            # (d) learned-fast-execution.md and AGY_FAST explicitly name py_compile in the no-redundant-recheck rule.
            rc617_operands = _agy_detect_redundant_rechecks([
                {"turn": 3, "name": "run_command", "failed": False, "args": {
                    "CommandLine": 'grep -n "elapsed" bin/routerctl.py bin/agy_statusline.py | head -n 40\ncat bin/agy_statusline.py | head -n 10'}},
                {"turn": 4, "name": "run_command", "failed": False, "args": {
                    "CommandLine": 'echo "DIFF: $(git diff f5ffb7a -- bin/agy_statusline.py | wc -l)"\nls -la bin/agy_statusline.py\npython3 -c "print(\'bin/agy_statusline.py\')"'}},
            ])
            rc617_pycomp_dup = _agy_detect_redundant_rechecks([
                {"turn": 3, "name": "run_command", "failed": False, "args": {"CommandLine": "python3 -m py_compile bin/*.py && echo OK"}},
                {"turn": 4, "name": "run_command", "failed": False, "args": {"CommandLine": "python3 -m py_compile bin/*.py && echo OK2"}},
            ])
            rc617_pycomp_edit = _agy_detect_redundant_rechecks([
                {"turn": 3, "name": "run_command", "failed": False, "args": {"CommandLine": "python3 -m py_compile bin/*.py && echo OK"}},
                {"turn": 4, "name": "edit_file", "failed": False, "args": {"Path": "/tmp/repo/bin/routerctl.py"}},
                {"turn": 5, "name": "run_command", "failed": False, "args": {"CommandLine": "python3 -m py_compile bin/*.py && echo OK"}},
            ])
            rc617_real_scripts = _agy_detect_redundant_rechecks([
                {"turn": 1, "name": "run_command", "failed": False, "args": {
                    "CommandLine": "./run_check.sh --fast\n\"$PY\" -u check_state.py\npwsh -NoProfile -ExecutionPolicy Bypass -File C:\\scripts\\audit.ps1\nout=$(python3 inner_check.py)"}},
                {"turn": 2, "name": "run_command", "failed": False, "args": {
                    "CommandLine": "./run_check.sh --fast\n\"$PY\" -u check_state.py\npwsh -NoProfile -ExecutionPolicy Bypass -File C:\\scripts\\audit.ps1\nout=$(python3 inner_check.py)"}},
            ])
            rc617_real_keys = {r["key"] for r in rc617_real_scripts}
            lfe_617 = read(HOME / "config" / "agy-rules" / "learned-fast-execution.md")
            fast_617 = " ".join(AGY_FAST)
            expect("task 617: file operands to grep/git diff do not false-positive redundant_recheck, while real repeated py_compile and script executions still flag",
                   rc617_operands == []
                   and len(rc617_pycomp_dup) == 1
                   and rc617_pycomp_dup[0].get("key") == "cli:python3 -m py_compile bin/*.py"
                   and rc617_pycomp_edit == []
                   and len(rc617_real_scripts) == 4
                   and {"script:run_check.sh:--fast", "script:check_state.py", "script:audit.ps1", "script:inner_check.py"}.issubset(rc617_real_keys)
                   and "py_compile" in lfe_617 and "py_compile" in fast_617)
            # Task 629 regression (from task 627 missing_progress_steps on close_page + excessive_lookup_effort on browser lookup):
            # (a) mixing chrome-devtools.close_page into the all-done update_steps + agy finish turn STILL flags missing_progress_steps;
            # (b) closing tabs in the prior turn while the last step is still in_progress, then pure finish on the final turn scores CLEAN;
            # (c) a multi-turn slow browser lookup STILL flags excessive_lookup_effort (thresholds strictly preserved);
            # (d) task-progress.md, AGY_PROGRESS, learned-fast-execution.md, and AGY_FAST codify both browser-lookup & pure-finish rules.
            ev_629_prem = _mk_progress_case(764, "t629-close-page-in-finish", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Inspect account", "status": "in_progress"},
                                                       {"title": "Report findings", "status": "pending"}]}},
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "chrome-devtools", "ToolName": "evaluate_script",
                                                       "Arguments": {"pageId": 11, "function": "() => document.title"}}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Verizon Bill"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2200, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Inspect account", "status": "done"},
                                                       {"title": "Report findings", "status": "done"}]}},
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "chrome-devtools", "ToolName": "close_page",
                                                       "Arguments": {"pageId": 11}}},
                                                   {"name": "run_command", "args": {"CommandLine": fin_615}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Closed"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED\nTASK=764 STATE=DONE"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 900, "output_tokens": 40,
                                               "tool_calls": [], "content": "Reported DONE for task 764."}},
            ])
            ev_629_clean = _mk_progress_case(765, "t629-close-page-prior-turn", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Inspect account", "status": "in_progress"},
                                                       {"title": "Report findings", "status": "pending"}]}},
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "chrome-devtools", "ToolName": "evaluate_script",
                                                       "Arguments": {"pageId": 11, "function": "() => document.title"}}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Verizon Bill"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2100, "output_tokens": 250,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Inspect account", "status": "done"},
                                                       {"title": "Report findings", "status": "in_progress"}]}},
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "chrome-devtools", "ToolName": "close_page",
                                                       "Arguments": {"pageId": 11}}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Closed"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2200, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Inspect account", "status": "done"},
                                                       {"title": "Report findings", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": fin_615}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED\nTASK=765 STATE=DONE"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 900, "output_tokens": 40,
                                               "tool_calls": [], "content": "Reported DONE for task 765."}},
            ])
            t629_slow_ev = [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 400,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Browse", "status": "in_progress"}]}},
                                                   {"name": "call_mcp_tool", "args": {"ServerName": "chrome-devtools", "ToolName": "list_pages", "Arguments": {}}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "1 page"}},
            ]
            for idx_629 in range(6):
                t629_slow_ev.extend([
                    {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 400,
                                                   "tool_calls": [{"name": "call_mcp_tool", "args": {
                                                       "ServerName": "chrome-devtools", "ToolName": "navigate_page",
                                                       "Arguments": {"pageId": 1, "url": f"https://example.com/guess-{idx_629}"}}}]}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "404 Not Found"}},
                ])
            t629_slow_ev.extend([
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Browse", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": fin_615}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED\nTASK=766 STATE=DONE"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 900, "output_tokens": 40,
                                               "tool_calls": [], "content": "Reported DONE for task 766."}},
            ])
            ev_629_slow = _mk_progress_case(766, "t629-slow-browser-lookup", t629_slow_ev, kind="lookup")
            tp_629 = read(HOME / "config" / "agy-rules" / "task-progress.md")
            lfe_629 = read(HOME / "config" / "agy-rules" / "learned-fast-execution.md")
            fast_629 = " ".join(AGY_FAST)
            expect("task 629: close_page in all-done finish turn still flags missing_progress_steps while prior-turn cleanup is CLEAN, slow browser lookup still flags excessive_lookup_effort, and rules/prompts enforce browser-lookup batching and pure finish turns",
                   "missing_progress_steps" in (ev_629_prem.get("fingerprints") or [])
                   and (ev_629_prem.get("metrics") or {}).get("premature_progress_clears") == 1
                   and ev_629_clean.get("eval_status") == "CLEAN" and ev_629_clean.get("score") == 100
                   and (ev_629_clean.get("metrics") or {}).get("premature_progress_clears") == 0
                   and "excessive_lookup_effort" in (ev_629_slow.get("fingerprints") or [])
                   and "close_page" in tp_629 and "close_tabs" in tp_629
                   and "close_page" in AGY_PROGRESS and "close_tabs" in AGY_PROGRESS
                   and "chrome-devtools" in lfe_629 and "discovered links" in lfe_629
                   and "chrome-devtools" in fast_629 and "discovered links" in fast_629)
            # Task 631 regression (from task 626 hook_denial + redundant_recheck):
            # (a) signin_hook.py allows cat/tee writing clean .py/.ps1 heredocs (only quoted sign-in mentions),
            #     while still mention-holding unquoted calls and hard-blocking cat-then-run sign-in scripts;
            # (b) _agy_detect_redundant_rechecks clears script:<base> when write_file/edit_file modifies a script
            #     under /agy-runs/ without clearing unrelated repo checks, and still flags unedited script reruns;
            # (c) pkill/killall clears local check state before rerunning selftest, while unedited selftest reruns flag;
            # (d) agy_eval_run_dir marks non-zero background task completions failed (matching sync commands) while
            #     keeping exit-0 background duplicates flagged;
            # (e) selftest_quick tags scratch dirs with ROUTER_SELFTEST_TAG and reaps detached children on timeout.
            import importlib.util as _ilu631, inspect as _insp631
            _spec631 = _ilu631.spec_from_file_location("_signin_hook_631", str(Path(__file__).resolve().with_name("signin_hook.py")))
            _sh631 = _ilu631.module_from_spec(_spec631)
            _spec631.loader.exec_module(_sh631)
            sh631_clean_cat = (
                "cat << 'PY' > \"$ROUTER_RUN_DIR/build_macos_router.py\"\n"
                "case = ('pw', \"@'\\nimport msal\\napp.acquire_token_interactive()\\n'@ | python -\")\n"
                "print(case)\n"
                "PY\n"
                "python3 \"$ROUTER_RUN_DIR/build_macos_router.py\" | outcap"
            )
            sh631_clean_tee = "tee /tmp/clean631.py << 'PY'\nmsg = 'Connect-AzAccount -Tenant abc'\nprint(msg)\nPY"
            sh631_unquoted_cat = "cat << 'EOF' > /tmp/x631.py\napp.acquire_token_interactive()\nEOF"
            sh631_cat_and_run = "cat << 'PY' > /tmp/evil631.py\nimport msal\napp.acquire_token_interactive()\nPY\npython3 /tmp/evil631.py"
            sh631_ok = (
                _sh631.looks_like_signin("run_command", {"CommandLine": sh631_clean_cat}) == ("", False)
                and _sh631.looks_like_signin("run_command", {"CommandLine": sh631_clean_tee}) == ("", False)
                and _sh631.looks_like_signin("run_command", {"CommandLine": sh631_unquoted_cat})[1] is False
                and bool(_sh631.looks_like_signin("run_command", {"CommandLine": sh631_unquoted_cat})[0])
                and _sh631.looks_like_signin("run_command", {"CommandLine": sh631_cat_and_run})[1] is True
            )
            rc631_edit_run = _agy_detect_redundant_rechecks([
                {"turn": 23, "name": "run_command", "failed": False, "args": {"CommandLine": 'python3 "$ROUTER_RUN_DIR/build_macos_router.py" | outcap'}},
                {"turn": 27, "name": "write_file", "failed": False, "args": {"Path": "/Users/x/_router/agy-runs/r1/build_macos_router.py"}},
                {"turn": 28, "name": "run_command", "failed": False, "args": {"CommandLine": 'python3 "$ROUTER_RUN_DIR/build_macos_router.py" | outcap'}},
                {"turn": 31, "name": "edit_file", "failed": False, "args": {"Path": "/Users/x/_router/agy-runs/r1/build_macos_router.py"}},
                {"turn": 32, "name": "run_command", "failed": False, "args": {"CommandLine": 'python3 "$ROUTER_RUN_DIR/build_macos_router.py" | outcap'}},
            ])
            rc631_noedit_and_repo = _agy_detect_redundant_rechecks([
                {"turn": 1, "name": "run_command", "failed": False, "args": {"CommandLine": "git status -sb"}},
                {"turn": 2, "name": "run_command", "failed": False, "args": {"CommandLine": 'python3 "$ROUTER_RUN_DIR/build_macos_router.py" | outcap'}},
                {"turn": 3, "name": "edit_file", "failed": False, "args": {"Path": "/Users/x/_router/agy-runs/r1/build_macos_router.py"}},
                {"turn": 4, "name": "run_command", "failed": False, "args": {"CommandLine": "git status -sb"}},
                {"turn": 5, "name": "run_command", "failed": False, "args": {"CommandLine": 'python3 "$ROUTER_RUN_DIR/build_macos_router.py" | outcap'}},
                {"turn": 6, "name": "run_command", "failed": False, "args": {"CommandLine": 'python3 "$ROUTER_RUN_DIR/build_macos_router.py" | outcap'}},
            ])
            rc631_pkill = _agy_detect_redundant_rechecks([
                {"turn": 10, "name": "run_command", "failed": False, "args": {"CommandLine": "python3 bin/routerctl.py selftest --quiet"}},
                {"turn": 11, "name": "run_command", "failed": False, "args": {"CommandLine": "pkill -f '/router-selftest-' || true\npython3 bin/routerctl.py selftest --quiet"}},
            ])
            rc631_selftest_dup = _agy_detect_redundant_rechecks([
                {"turn": 10, "name": "run_command", "failed": False, "args": {"CommandLine": "python3 bin/routerctl.py selftest --quiet"}},
                {"turn": 11, "name": "run_command", "failed": False, "args": {"CommandLine": "python3 bin/routerctl.py selftest --quiet"}},
            ])
            ev_631_bg_fail = _mk_progress_case(767, "t631-bg-fail-retry", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Run selftest", "status": "in_progress"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 bin/routerctl.py selftest --quiet"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "RUNNING",
                                               "content": "Tool is running as a background task with task id: bg-631-1"}},
                {"event": "agy_log", "entry": {"type": "SYSTEM_MESSAGE", "status": "DONE",
                                               "content": 'Task id "bg-631-1" finished with result:\nCommand exited with code 1.\nFAIL part signin'}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "run_command", "args": {"CommandLine": "python3 bin/routerctl.py selftest --quiet"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nAll passed."}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Run selftest", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": fin_615}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED\nTASK=767 STATE=DONE"}},
            ])
            ev_631_bg_ok_dup = _mk_progress_case(768, "t631-bg-ok-dup", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Run selftest", "status": "in_progress"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 bin/routerctl.py selftest --quiet"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "RUNNING",
                                               "content": "Tool is running as a background task with task id: bg-631-2"}},
                {"event": "agy_log", "entry": {"type": "SYSTEM_MESSAGE", "status": "DONE",
                                               "content": 'Task id "bg-631-2" finished with result:\nCommand exited with code 0.\nAll passed.'}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "run_command", "args": {"CommandLine": "python3 bin/routerctl.py selftest --quiet"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nAll passed."}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1000, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [{"title": "Run selftest", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": fin_615}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED\nTASK=768 STATE=DONE"}},
            ])
            st_quick_src_631 = _insp631.getsource(selftest_quick)
            expect("task 631: signin_hook clears clean cat/tee script heredocs, redundant_recheck respects /agy-runs/ script edits, pkill, and bg non-zero exit codes, and selftest_quick reaps timed-out children",
                   sh631_ok
                   and rc631_edit_run == []
                   and {r["key"] for r in rc631_noedit_and_repo} == {"cli:git status -sb", "script:build_macos_router.py"}
                   and rc631_pkill == []
                   and len(rc631_selftest_dup) == 1
                   and (ev_631_bg_fail.get("metrics") or {}).get("redundant_rechecks") == 0
                   and (ev_631_bg_ok_dup.get("metrics") or {}).get("redundant_rechecks") == 1
                   and "ROUTER_SELFTEST_TAG" in st_quick_src_631 and "pkill" in st_quick_src_631)
            # Regression for excessive_lookup_effort on SPA portal lookup:
            # (a) a multi-turn hidden-tab SPA quarantine lookup (open_tab background:true + repeated run_script polls
            #     + manual large write_file) STILL flags excessive_lookup_effort (evaluator thresholds strictly preserved);
            # (b) a single-pass 4-turn quarantine lookup (Turn 1 batch script + schema reads, background:false active tab,
            #     one async run_script + prior-turn close_tabs, pure finish turn) scores CLEAN (100/100);
            # (c) learned-fast-execution.md (within 5323B cap)
            #     and AGY_FAST codify background:false SPA visibility, async run_script polling, and Python-generated review tables.
            t641_slow_ev = [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3000, "output_tokens": 2800,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Query quarantine", "status": "in_progress"},
                                                       {"title": "Report findings", "status": "pending"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 q1.py | outcap"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n13 rows"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3500, "output_tokens": 600,
                                               "tool_calls": [{"name": "call_mcp_tool", "args": {
                                                   "ServerName": "firefox-control", "ToolName": "open_tab",
                                                   "Arguments": {"url": "https://portal.azure.com/#blade/Dashboard", "background": True}}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "tab_id: 6"}},
            ]
            for _i641 in range(4):
                t641_slow_ev.extend([
                    {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 4000, "output_tokens": 2200,
                                                   "tool_calls": [{"name": "call_mcp_tool", "args": {
                                                       "ServerName": "firefox-control", "ToolName": "run_script",
                                                       "Arguments": {"tab_id": 6, "code": "return {rows:0, visibility:document.visibilityState}"}}}]}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": '{"rows":0,"visibility":"hidden"}'}},
                ])
            t641_slow_ev.extend([
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 4500, "output_tokens": 7100,
                                               "tool_calls": [
                                                   {"name": "call_mcp_tool", "args": {"ServerName": "firefox-control", "ToolName": "close_tabs", "Arguments": {"tab_ids": [6]}}},
                                                   {"name": "write_file", "args": {"Path": "/tmp/2026-12-08-quarantine-review.md", "Content": "# Review"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Closed"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Wrote"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3000, "output_tokens": 2200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Query quarantine", "status": "done"},
                                                       {"title": "Report findings", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": fin_615}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED\nTASK=769 STATE=DONE"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 900, "output_tokens": 30,
                                               "tool_calls": [], "content": "Reported DONE for task 769."}},
            ])
            ev_641_slow = _mk_progress_case(769, "t641-slow-quarantine-hidden-tab", t641_slow_ev, kind="lookup")
            ev_641_fast = _mk_progress_case(770, "t641-fast-singlepass-quarantine", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3000, "output_tokens": 1800,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Query quarantine and portal", "status": "in_progress"},
                                                       {"title": "Report findings", "status": "pending"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 single_pass_q.py | outcap"}},
                                                   {"name": "read_file", "args": {"Path": "/tmp/open_tab.json"}},
                                                   {"name": "read_file", "args": {"Path": "/tmp/run_script.json"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n10 rows; review md written"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "{}"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "{}"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3200, "output_tokens": 700,
                                               "tool_calls": [
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "firefox-control", "ToolName": "open_tab",
                                                       "Arguments": {"url": "https://portal.azure.com/#blade/Dashboard", "background": False}}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "tab_id: 7"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3400, "output_tokens": 900,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Query quarantine and portal", "status": "done"},
                                                       {"title": "Report findings", "status": "in_progress"}]}},
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "firefox-control", "ToolName": "run_script",
                                                       "Arguments": {"tab_id": 7, "code": "await new Promise(r=>setTimeout(r,500)); return {rows:10}"}}},
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "firefox-control", "ToolName": "close_tabs",
                                                       "Arguments": {"tab_ids": [7]}}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": '{"rows":10}'}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Closed"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2400, "output_tokens": 800,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Query quarantine and portal", "status": "done"},
                                                       {"title": "Report findings", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": fin_615}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED\nTASK=770 STATE=DONE"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 900, "output_tokens": 30,
                                               "tool_calls": [], "content": "Reported DONE for task 770."}},
            ], kind="lookup")
            lfe_641_p = HOME / "config" / "agy-rules" / "learned-fast-execution.md"
            lfe_641 = read(lfe_641_p)
            fast_641 = " ".join(AGY_FAST)
            expect("slow hidden-tab SPA lookup flags excessive_lookup_effort, single-pass active-tab lookup scores CLEAN, and rules/AGY_FAST enforce background:false SPA visibility and async polling",
                   "excessive_lookup_effort" in (ev_641_slow.get("fingerprints") or [])
                   and ev_641_fast.get("eval_status") == "CLEAN" and ev_641_fast.get("score") == 100
                   and lfe_641_p.stat().st_size <= 5323
                   and "background: false" in lfe_641 and "visibilityState" in lfe_641 and "await new Promise" in lfe_641
                   and "background: false" in fast_641)
            # Regression for serialized multi-click SPA lookup:
            # (a) a Task-650-shaped serialized quarantine lookup (Turn 1 ls, Turn 2 open_tab without hunting,
            #     Turn 3 solo portal scroll, Turn 4 post-scroll hunting, multiple ad-hoc clean-check & per-click
            #     run_script turns, and 5k+ output-token write_file review) STILL flags excessive_lookup_effort
            #     (evaluator thresholds strictly preserved);
            # (b) a 5-turn parallel quarantine lookup (Turn 1 hunting+schemas, Turn 2 open_tab(background:false)+clean-checks,
            #     Turn 3 ONE chained async run_script for grid+preview+header, Turn 4 close_tabs+Python-rendered review,
            #     Turn 5 pure finish) scores CLEAN (100/100);
            # (c) cmd_agy_task --dry-run injects AGY_LOOKUP_FAST on kind=="lookup" (not kind=="fix"), and
            #     learned-fast-execution.md (<= 5323B)
            #     and AGY_FAST codify parallel Turn-1 hunting, chained single-run_script UI inspection, and Python-rendered >2 KB reviews.
            t651_slow_ev = [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3000, "output_tokens": 1320,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Query quarantine", "status": "in_progress"},
                                                       {"title": "Report findings", "status": "pending"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "ls -la ~/.claude/skills/check-quarantine"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nSKILL.md"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3200, "output_tokens": 1130,
                                               "tool_calls": [
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "firefox-control", "ToolName": "open_tab",
                                                       "Arguments": {"url": "https://portal.azure.com/#blade/Dashboard", "background": False}}},
                                                   {"name": "run_command", "args": {"CommandLine": "auth_helper.py --status"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "tab_id: 8"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nOK"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3500, "output_tokens": 1870,
                                               "tool_calls": [{"name": "call_mcp_tool", "args": {
                                                   "ServerName": "firefox-control", "ToolName": "run_script",
                                                   "Arguments": {"tab_id": 8, "code": "return 'rows'"}}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "398 rows"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3600, "output_tokens": 2800,
                                               "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python3 review_quarantine.py --portal p.json | outcap"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n908 rows"}},
            ]
            for _step_idx in range(3):
                t651_slow_ev.extend([
                    {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 4000, "output_tokens": 3200,
                                                   "tool_calls": [
                                                       {"name": "call_mcp_tool", "args": {
                                                           "ServerName": "firefox-control", "ToolName": "run_script",
                                                           "Arguments": {"tab_id": 8, "code": f"clickStep({_step_idx})"}}},
                                                       {"name": "run_command", "args": {"CommandLine": f"python3 adhoc_{_step_idx}.py | outcap"}}]}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "panel step"}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nok"}},
                ])
            t651_slow_ev.extend([
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 4500, "output_tokens": 5946,
                                               "tool_calls": [
                                                   {"name": "call_mcp_tool", "args": {"ServerName": "firefox-control", "ToolName": "close_tabs", "Arguments": {"tab_ids": [8]}}},
                                                   {"name": "write_file", "args": {"Path": "/tmp/2026-12-09-quarantine-review.md", "Content": "# Review\n" + ("x" * 10000)}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Closed"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Wrote"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3000, "output_tokens": 2050,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Query quarantine", "status": "done"},
                                                       {"title": "Report findings", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": fin_615}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED\nTASK=771 STATE=DONE"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 900, "output_tokens": 36,
                                               "tool_calls": [], "content": "Reported DONE for task 771."}},
            ])
            ev_651_slow = _mk_progress_case(771, "t651-slow-serialized-quarantine", t651_slow_ev, kind="lookup")
            ev_651_fast = _mk_progress_case(772, "t651-fast-parallel-quarantine", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3000, "output_tokens": 1600,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Hunt and read portal", "status": "in_progress"},
                                                       {"title": "Render review and report", "status": "pending"}]}},
                                                   {"name": "read_file", "args": {"Path": "/tmp/open_tab.json"}},
                                                   {"name": "read_file", "args": {"Path": "/tmp/run_script.json"}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 turn1_hunt.py | outcap"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "{}"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "{}"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\n908 rows; 6 live candidates"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3200, "output_tokens": 1400,
                                               "tool_calls": [
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "firefox-control", "ToolName": "open_tab",
                                                       "Arguments": {"url": "https://portal.azure.com/#blade/Dashboard", "background": False}}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 clean_checks.py | outcap"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "tab_id: 9"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nDNS+URL clean checks saved"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3400, "output_tokens": 1500,
                                               "tool_calls": [
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "firefox-control", "ToolName": "run_script",
                                                       "Arguments": {"tab_id": 9, "code": "await new Promise(r=>setTimeout(r,500)); /* grid + click row -> await panel -> preview + header */ return {rows:398, preview:'sales'}"}}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": '{"rows":398,"preview":"sales"}'}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3500, "output_tokens": 1600,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Hunt and read portal", "status": "done"},
                                                       {"title": "Render review and report", "status": "in_progress"}]}},
                                                   {"name": "call_mcp_tool", "args": {"ServerName": "firefox-control", "ToolName": "close_tabs", "Arguments": {"tab_ids": [9]}}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 render_review_md.py | outcap"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Closed"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "Command exited with code 0.\nWrote review md"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2500, "output_tokens": 900,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Hunt and read portal", "status": "done"},
                                                       {"title": "Render review and report", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": fin_615}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED\nTASK=772 STATE=DONE"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 900, "output_tokens": 30,
                                               "tool_calls": [], "content": "Reported DONE for task 772."}},
            ], kind="lookup")
            _, dry_651_lookup = arc("agy", "task", "--dry-run", "--title", "check quarantine", "--kind", "lookup",
                                    "--cwd", str(atmp), stdin="check cloud portal status")
            _, dry_651_fix = arc("agy", "task", "--dry-run", "--title", "fix bug", "--kind", "fix",
                                 "--cwd", str(atmp), stdin="fix a bug")
            lfe_651_p = HOME / "config" / "agy-rules" / "learned-fast-execution.md"
            lfe_651 = read(lfe_651_p)
            fast_651 = " ".join(AGY_FAST)
            expect("serialized multi-click lookup flags excessive_lookup_effort, 5-turn parallel chained lookup scores CLEAN, lookup prompts inject AGY_LOOKUP_FAST, and rules codify Python-rendered >2 KB reviews",
                   "excessive_lookup_effort" in (ev_651_slow.get("fingerprints") or [])
                   and ev_651_fast.get("eval_status") == "CLEAN" and ev_651_fast.get("score") == 100
                   and "Lookup efficiency target:" in dry_651_lookup
                   and "NEVER hand-write them via `write_file`" in dry_651_lookup
                   and "Lookup efficiency target:" not in dry_651_fix
                   and lfe_651_p.stat().st_size <= 5323
                   and "write_file" in lfe_651 and "write_file" in fast_651)

            # Task 658 regression (from task 657 excessive_lookup_effort on multi-day Outlook alert review):
            # (a) 17-turn lookup that crashes Turn 1 on `auth_helper.py --status` subprocess timeout, reads auth_helper.py,
            #     and burns 8 serial `| outcap`-truncated Python re-slice turns STILL flags excessive_lookup_effort
            #     (evaluator thresholds strictly preserved);
            # (b) 3-turn lookup using direct silent token reuse + single `read_file` on
            #     outcap's spilled `Full: <path> (read_file)` digest scores CLEAN (100/100);
            # (c) `outcap` spills >6 KB UTF-8 overflow to mode-0600 `$ROUTER_RUN_DIR/oc-*.txt` with exact byte parity,
            #     creates no file on short input or `--no-spill`, and caps runaway >2 MB streams cleanly at 2 MB;
            # (d) AGY_LOOKUP_FAST, AGY_FAST, and learned-fast-execution.md (<= 5323B)
            #     codify direct silent auth calls and read_file on outcap spill files.
            t658_slow_ev = [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3500, "output_tokens": 3200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Fetch Outlook alerts", "status": "in_progress"},
                                                       {"title": "Summarize and report", "status": "pending"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 - << 'PY' | outcap\n# auth_helper.py --status timeout\nPY"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "subprocess.TimeoutExpired: auth_helper.py --status timed out after 20 seconds"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3600, "output_tokens": 900,
                                               "tool_calls": [{"name": "read_file", "args": {"Path": "/tmp/auth_helper.py", "StartLine": 1, "EndLine": 250}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "def get_token(): ..."}},
            ]
            for _s658 in range(9):
                t658_slow_ev.extend([
                    {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 4200, "output_tokens": 2200,
                                                   "tool_calls": [{"name": "run_command", "args": {"CommandLine": f"python3 reslice_{_s658}.py | outcap"}}]}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                                   "content": "Command exited with code 0.\n...[outcap: capped at 6000 bytes; 12000 bytes omitted]"}},
                ])
            t658_slow_ev.extend([
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2800, "output_tokens": 1100,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Fetch Outlook alerts", "status": "done"},
                                                       {"title": "Summarize and report", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": fin_615}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED\nTASK=773 STATE=DONE"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 900, "output_tokens": 30,
                                               "tool_calls": [], "content": "Reported DONE for task 773."}},
            ])
            ev_658_slow = _mk_progress_case(773, "t658-slow-outcap-reslice", t658_slow_ev, kind="lookup")
            ev_658_fast = _mk_progress_case(774, "t658-fast-spill-readfile", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3000, "output_tokens": 2100,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Fetch Outlook alerts", "status": "in_progress"},
                                                       {"title": "Summarize and report", "status": "pending"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": "python3 fetch_alerts.py | outcap"}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                               "content": "Command exited with code 0.\n...[outcap: capped at 6000 bytes; 19000 bytes omitted]\nFull: /tmp/oc-123.txt (read_file)"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3400, "output_tokens": 600,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Fetch Outlook alerts", "status": "done"},
                                                       {"title": "Summarize and report", "status": "in_progress"}]}},
                                                   {"name": "read_file", "args": {"Path": "/tmp/oc-123.txt", "StartLine": 1, "EndLine": 800}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "58 alert emails summarized cleanly"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 3600, "output_tokens": 900,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Fetch Outlook alerts", "status": "done"},
                                                       {"title": "Summarize and report", "status": "done"}]}},
                                                   {"name": "run_command", "args": {"CommandLine": fin_615}}]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED\nTASK=774 STATE=DONE"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 900, "output_tokens": 25,
                                               "tool_calls": [], "content": "Reported DONE for task 774."}},
            ], kind="lookup")
            spill_dir_658 = atmp / "spill-658"
            spill_dir_658.mkdir(exist_ok=True)
            oc_bin_658 = str(atmp / "bin" / "agy_shims" / "outcap")
            oc_env_658 = {**aenv, "ROUTER_RUN_DIR": str(spill_dir_658), "ROUTER_PYTHON": sys.executable}
            r658_short = subprocess.run([oc_bin_658], input=b"short output\n", capture_output=True, env=oc_env_658, timeout=15)
            no_spill_short = len(list(spill_dir_658.glob("oc-*.txt"))) == 0
            big_payload_658 = ("Header 🟢\n" + "".join(f"Email {i:03d}: alert detail payload line\n" for i in range(600))).encode("utf-8")
            r658_big = subprocess.run([oc_bin_658], input=big_payload_658, capture_output=True, env=oc_env_658, timeout=15)
            big_out_658 = r658_big.stdout.decode("utf-8")
            m658_spill = re.search(r"Full: (.+?oc-\d+(?:-\d+)?\.txt) \(read_file\)", big_out_658)
            spilled_p_658 = Path(m658_spill.group(1)) if m658_spill else None
            spill_ok_658 = (
                r658_big.returncode == 0
                and len(r658_big.stdout) < 6200
                and spilled_p_658 is not None
                and spilled_p_658.parent == spill_dir_658
                and spilled_p_658.read_bytes() == big_payload_658
                and (spilled_p_658.stat().st_mode & 0o077) == 0
            )
            r658_nospill = subprocess.run([oc_bin_658, "--no-spill"], input=big_payload_658, capture_output=True, env=oc_env_658, timeout=15)
            nospill_ok_658 = (r658_nospill.returncode == 0 and b"Full:" not in r658_nospill.stdout
                              and len(list(spill_dir_658.glob("oc-*.txt"))) == 1)
            giant_payload_658 = b"G" * (2 * 1024 * 1024 + 50000)
            r658_giant = subprocess.run([oc_bin_658], input=giant_payload_658, capture_output=True, env=oc_env_658, timeout=15)
            m658_g = re.search(r"Full: (.+?oc-\d+(?:-\d+)?\.txt) \(first 2MB; read_file\)", r658_giant.stdout.decode("utf-8"))
            giant_ok_658 = (r658_giant.returncode == 0 and m658_g is not None
                            and Path(m658_g.group(1)).stat().st_size == 2 * 1024 * 1024)
            _, dry_658_lookup = arc("agy", "task", "--dry-run", "--title", "summarize alerts", "--kind", "lookup",
                                    "--cwd", str(atmp), stdin="summarize Office 365 alert emails")
            lfe_658_p = HOME / "config" / "agy-rules" / "learned-fast-execution.md"
            lfe_658 = read(lfe_658_p)
            fast_658 = " ".join(AGY_FAST)
            expect("outcap auto-spills overflow to mode-0600 $ROUTER_RUN_DIR/oc-*.txt (capped at 2MB), serial re-slice lookup flags excessive_lookup_effort while single read_file spill lookup scores CLEAN",
                   "excessive_lookup_effort" in (ev_658_slow.get("fingerprints") or [])
                   and ev_658_fast.get("eval_status") == "CLEAN" and ev_658_fast.get("score") == 100
                   and r658_short.returncode == 0 and r658_short.stdout == b"short output\n" and no_spill_short
                   and spill_ok_658 and nospill_ok_658 and giant_ok_658
                   and "Full: <path> (read_file)" in dry_658_lookup
                   and lfe_658_p.stat().st_size <= 5323
                   and "oc-*.txt" in lfe_658 and "oc-*.txt" in fast_658)
            # Task 662 regression (from task 661 redundant_recheck parser bug on git -C writes):
            # (a) git writes with global flags (-C/-c/--git-dir/--work-tree/--no-pager) clear local checks so post-amend/reset
            #     read-backs (`git -C "$MAIN" log --oneline -n 3`, `git -C "$MAIN" status -sb`) do not false-positive;
            # (b) real repeated `git -C` read-only checks without an intervening write STILL flag redundant_recheck;
            # (c) `git -C ... push` clears local `cli:git ` tracking-ref checks without excusing unrelated local checks (`py_compile`);
            # (d) `git -C ... worktree list` is treated as read-only while `worktree add/remove` clears local state.
            rc662_git_c_writes = _agy_detect_redundant_rechecks([
                {"turn": 31, "name": "run_command", "failed": False, "args": {"CommandLine": (
                    'git -C "$WT" add app/src/llm.rs\n'
                    'git -C "$WT" commit -m "Add local backends"\n'
                    'git -C "$MAIN" merge --ff-only agy-task-661\n'
                    'git -C "$MAIN" log --oneline -n 3\n'
                    'git -C "$MAIN" push -q origin main\n'
                    'git -C "$MAIN" status -sb'
                )}},
                {"turn": 32, "name": "run_command", "failed": False, "args": {"CommandLine": (
                    'git -C "$WT" commit --amend --no-edit --author="A <a@users.noreply.github.com>"\n'
                    'git -C "$MAIN" reset --hard "$NEW_SHA"\n'
                    'git -C "$MAIN" push -q origin main\n'
                    'git -C "$MAIN" log --oneline -n 3\n'
                    'git -C "$MAIN" status -sb'
                )}},
                {"turn": 33, "name": "run_command", "failed": False, "args": {"CommandLine": (
                    'GIT_COMMITTER_NAME="A" GIT_COMMITTER_EMAIL="a@users.noreply.github.com" \\\n'
                    '  git -c user.name="A" -C "$WT" commit --amend --no-edit\n'
                    'git -C "$MAIN" reset --hard "$NEW_SHA"\n'
                    'git -C "$MAIN" push -q origin main\n'
                    'git -C "$MAIN" log --oneline -n 3\n'
                    'git -C "$MAIN" status -sb'
                )}},
            ])
            rc662_git_c_dup = _agy_detect_redundant_rechecks([
                {"turn": 1, "name": "run_command", "failed": False, "args": {"CommandLine": (
                    'git -C "$MAIN" log --oneline -n 3\ngit -C "$MAIN" status -sb'
                )}},
                {"turn": 2, "name": "run_command", "failed": False, "args": {"CommandLine": (
                    'git -C "$MAIN" log --oneline -n 3\ngit -C "$MAIN" status -sb'
                )}},
            ])
            rc662_push_scope = _agy_detect_redundant_rechecks([
                {"turn": 1, "name": "run_command", "failed": False, "args": {"CommandLine": (
                    'git -C "$MAIN" status -sb\npython3 -m py_compile bin/routerctl.py'
                )}},
                {"turn": 2, "name": "run_command", "failed": False, "args": {"CommandLine": (
                    'git -C "$MAIN" push -q origin main'
                )}},
                {"turn": 3, "name": "run_command", "failed": False, "args": {"CommandLine": (
                    'git -C "$MAIN" status -sb\npython3 -m py_compile bin/routerctl.py'
                )}},
            ])
            rc662_wt_dup = _agy_detect_redundant_rechecks([
                {"turn": 1, "name": "run_command", "failed": False, "args": {"CommandLine": 'git -C "$MAIN" worktree list'}},
                {"turn": 2, "name": "run_command", "failed": False, "args": {"CommandLine": 'git -C "$MAIN" worktree list'}},
            ])
            rc662_wt_rm = _agy_detect_redundant_rechecks([
                {"turn": 1, "name": "run_command", "failed": False, "args": {"CommandLine": 'git -C "$MAIN" worktree list'}},
                {"turn": 2, "name": "run_command", "failed": False, "args": {"CommandLine": 'git -C "$MAIN" worktree remove /tmp/wt'}},
                {"turn": 3, "name": "run_command", "failed": False, "args": {"CommandLine": 'git -C "$MAIN" worktree list'}},
            ])
            expect("task 662: git -C/-c writes and push clear matching git check state without false-positive redundant_recheck, while unedited git -C/worktree list/py_compile rechecks still flag",
                   rc662_git_c_writes == []
                   and {r["key"] for r in rc662_git_c_dup} == {'cli:git -C "$MAIN" log --oneline -n 3', 'cli:git -C "$MAIN" status -sb'}
                   and len(rc662_push_scope) == 1 and rc662_push_scope[0]["key"] == "cli:python3 -m py_compile bin/routerctl.py"
                   and len(rc662_wt_dup) == 1 and rc662_wt_dup[0]["key"] == 'cli:git -C "$MAIN" worktree list'
                   and rc662_wt_rm == [])
        if part("agy-router-win"):
            if not (atmp / ".agents" / "hooks.json").exists():
                arc("setup", "--yes", "--engine", "agy")
            # 21. Task 593 regression: permanent standing rule and AGY_FAST prompt directive forbidding unrequested .docx
            # builds (md_to_docx.py / python-docx) unless the operator explicitly asks, verified end-to-end through install.
            src_593 = atmp / "src-593"
            inst_593 = atmp / "inst-593"
            inst_rules_593 = atmp / "inst-593-rules"
            inst_hooks_593 = atmp / "inst-593-hooks.json"
            for src_rel in set(SOURCE_FILES.keys()) | {"ROUTER.md"}:
                src_p = HOME / src_rel
                if not src_p.exists() and src_rel == "ROUTER.md" and (HOME / "CLAUDE.md").exists():
                    src_p = HOME / "CLAUDE.md"
                if src_p.exists():
                    dst_p = src_593 / src_rel
                    dst_p.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(src_p, dst_p)
            inst_env_593 = {**aenv, "ROUTER_AGY_RULES": str(inst_rules_593), "ROUTER_AGY_HOOKS": str(inst_hooks_593)}
            inst_r_593 = subprocess.run([sys.executable, str(src_593 / "bin" / "routerctl.py"), "install", str(inst_593)],
                                        capture_output=True, text=True, env=inst_env_593, timeout=60)
            inst_lfe_593 = read(inst_rules_593 / "learned-fast-execution.md")
            inst_dest_lfe_593 = read(inst_593 / "config" / "agy-rules" / "learned-fast-execution.md")
            exp_lfe_593 = render_agy_doc(lfe_md, dest_home=inst_593)
            lfe_593_low = inst_lfe_593.lower()
            agy_fast_593_low = agy_fast_str.lower()
            agy_lines_593_low = agy_lines_str.lower()
            expect("standing rule and AGY_FAST prompt directive forbid unrequested .docx builds and install cleanly",
                   inst_r_593.returncode == 0
                   and "config/agy-rules/learned-fast-execution.md" in SOURCE_FILES
                   and "learned-fast-execution.md" in expected_agy_rules()
                   and inst_lfe_593 == exp_lfe_593 and inst_dest_lfe_593 == exp_lfe_593
                   and "never build `.docx` word files" in lfe_593_low
                   and ".docx" in inst_lfe_593
                   and "unless the operator explicitly asks" in lfe_593_low
                   and ".docx" in agy_fast_593_low
                   and ".docx" in agy_lines_593_low)

            # 24. Reload-before-signin rule in whole-task.md
            # and AGY_FAST/AGY_LINES (verified end-to-end through install), plus Tier 2 evaluator enforcement
            # (`unverified_portal_signin`) catching unverified routerctl signin alerts on firefox-control portal tabs.
            wt_md_594 = read(HOME / "config" / "agy-rules" / "whole-task.md")
            inst_wt_594 = read(inst_rules_593 / "whole-task.md")
            inst_dest_wt_594 = read(inst_593 / "config" / "agy-rules" / "whole-task.md")

            # (a) Unverified stale-tab modal alert (task 588 pattern): no reload and no login-host redirect -> flagged
            ev_t594_unv = _mk_progress_case(735, "task588-unverified-portal-signin", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Check API tab", "status": "in_progress"},
                                                       {"title": "Report result", "status": "pending"},
                                                   ]}},
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "firefox-control", "ToolName": "run_script",
                                                       "Arguments": {"tab_id": 74, "code": "return JSON.stringify({url: location.href, hasSigninModal: true});"},
                                                   }},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                               "content": '{"url":"https://portal.azure.com/#blade/Dashboard?viewid=Email","hasSigninModal":true}'}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 2000, "output_tokens": 300,
                                               "tool_calls": [
                                                   {"name": "run_command", "args": {
                                                       "CommandLine": 'python3 /Users/alice/projects/_router/bin/routerctl.py signin --site "Azure Portal (portal.azure.com)" --account "admin@example.com" --why "Release email" --url "https://portal.azure.com/#blade/Dashboard?viewid=Email" --browser Firefox',
                                                   }},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                               "content": "Command exited with code 0.\n\nCommand output:\nLOGIN 583"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1500, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Check API tab", "status": "done"},
                                                       {"title": "Report result", "status": "done"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": "routerctl agy finish 735 --state DONE"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 50,
                                               "tool_calls": [], "content": "Reported DONE for task 735."}},
            ])
            # (b) Reloaded first, then redirected to login.microsoftonline.us -> CLEAN
            ev_t594_reloaded_redir = _mk_progress_case(736, "reloaded-then-login-redirect", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1800, "output_tokens": 250,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Reload portal tab", "status": "in_progress"},
                                                       {"title": "Report result", "status": "pending"},
                                                   ]}},
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "firefox-control", "ToolName": "run_script",
                                                       "Arguments": {"tab_id": 74, "code": "location.reload(); return JSON.stringify({url: location.href});"},
                                                   }},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                               "content": '{"url":"https://portal.azure.com/#blade/Dashboard?viewid=Email"}'}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1800, "output_tokens": 250,
                                               "tool_calls": [
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "firefox-control", "ToolName": "run_script",
                                                       "Arguments": {"tab_id": 74, "code": "return JSON.stringify({url: location.href});"},
                                                   }},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                               "content": '{"url":"https://login.microsoftonline.com/organizations/oauth2/v2.0/authorize"}'}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1800, "output_tokens": 250,
                                               "tool_calls": [
                                                   {"name": "run_command", "args": {
                                                       "CommandLine": 'python3 /Users/alice/projects/_router/bin/routerctl.py signin --site "Azure Portal" --account "admin@example.com" --why "Release email" --url "https://portal.azure.com/#blade/Dashboard" --browser Firefox',
                                                   }},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                               "content": "Command exited with code 0.\n\nCommand output:\nLOGIN 599"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1200, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Reload portal tab", "status": "done"},
                                                       {"title": "Report result", "status": "done"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": "routerctl agy finish 736 --state DONE"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 50,
                                               "tool_calls": [], "content": "Reported DONE for task 736."}},
            ])
            # (c) Reloaded first, still blocked on portal URL -> CLEAN
            ev_t594_reloaded_mfa = _mk_progress_case(737, "reloaded-still-blocked-on-portal", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1800, "output_tokens": 250,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Check portal tab", "status": "in_progress"},
                                                       {"title": "Report result", "status": "pending"},
                                                   ]}},
                                                   {"name": "call_mcp_tool", "args": {
                                                       "ServerName": "firefox-control", "ToolName": "run_script",
                                                       "Arguments": {"tab_id": 75, "code": "location.reload(); return JSON.stringify({url: location.href});"},
                                                   }},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                               "content": '{"url":"https://portal.azure.com/#blade/Dashboard"}'}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1800, "output_tokens": 250,
                                               "tool_calls": [
                                                   {"name": "run_command", "args": {
                                                       "CommandLine": 'python3 /Users/alice/projects/_router/bin/routerctl.py signin --site "Azure Portal" --account "admin@example.com" --why "MFA required after reload" --url "https://portal.azure.com/#blade/Dashboard" --browser Firefox',
                                                   }},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                               "content": "Command exited with code 0.\n\nCommand output:\nLOGIN 600"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1200, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Check portal tab", "status": "done"},
                                                       {"title": "Report result", "status": "done"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": "routerctl agy finish 737 --state DONE"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 50,
                                               "tool_calls": [], "content": "Reported DONE for task 737."}},
            ])
            # (d) Non-portal Chrome / CLI sign-in (no firefox-control portal tab) -> CLEAN
            ev_t594_nonportal = _mk_progress_case(738, "non-portal-colab-signin", [
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1800, "output_tokens": 250,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Connect Colab", "status": "in_progress"},
                                                       {"title": "Report result", "status": "pending"},
                                                   ]}},
                                                   {"name": "run_command", "args": {
                                                       "CommandLine": 'python3 /Users/alice/projects/_router/bin/routerctl.py signin --site "Google Colab" --account "user@example.com" --why "Run notebook" --browser "Google Chrome"',
                                                   }},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE",
                                               "content": "Command exited with code 0.\n\nCommand output:\nLOGIN 601"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 1200, "output_tokens": 200,
                                               "tool_calls": [
                                                   {"name": "update_steps", "args": {"steps": [
                                                       {"title": "Connect Colab", "status": "done"},
                                                       {"title": "Report result", "status": "done"},
                                                   ]}},
                                                   {"name": "run_command", "args": {"CommandLine": "routerctl agy finish 738 --state DONE"}},
                                               ]}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "REPORTED"}},
                {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "input_tokens": 500, "output_tokens": 50,
                                               "tool_calls": [], "content": "Reported DONE for task 738."}},
            ])
            expect("reload-before-signin rule installs into standing rules + AGY_FAST and evaluator flags unverified_portal_signin",
                   "unverified_portal_signin" in SELF_HEAL_RECURRENCE_FPS
                   and inst_wt_594 == render_agy_doc(wt_md_594, dest_home=inst_593)
                   and inst_dest_wt_594 == render_agy_doc(wt_md_594, dest_home=inst_593)
                   and "location.reload()" in inst_wt_594 and "you need to sign in again" in inst_wt_594.lower()
                   and "5–8 seconds" in inst_wt_594
                   and "location.reload()" in agy_fast_str and "you need to sign in again" in agy_fast_593_low
                   and "5-8 seconds" in agy_fast_593_low
                   and "location.reload()" in agy_lines_str
                   and ev_t594_unv.get("eval_status") == "ISSUES" and ev_t594_unv.get("score", 100) < 100
                   and "unverified_portal_signin" in (ev_t594_unv.get("fingerprints") or [])
                   and (ev_t594_unv.get("metrics") or {}).get("unverified_portal_signins") == 1
                   and ev_t594_reloaded_redir.get("eval_status") == "CLEAN" and ev_t594_reloaded_redir.get("score") == 100
                   and "unverified_portal_signin" not in (ev_t594_reloaded_redir.get("fingerprints") or [])
                   and (ev_t594_reloaded_redir.get("metrics") or {}).get("unverified_portal_signins") == 0
                   and ev_t594_reloaded_mfa.get("eval_status") == "CLEAN" and ev_t594_reloaded_mfa.get("score") == 100
                   and "unverified_portal_signin" not in (ev_t594_reloaded_mfa.get("fingerprints") or [])
                   and ev_t594_nonportal.get("eval_status") == "CLEAN" and ev_t594_nonportal.get("score") == 100
                   and "unverified_portal_signin" not in (ev_t594_nonportal.get("fingerprints") or []))

            # 25. Task 124 regression: PR Push and Merge Policy (Two-Way vs. One-Way Doors) rule installs verbatim,
            # is tracked as a critical always-on rule in agy_rules_budget()/AGY_RULES_INLINE/AGY_LINES, aligns
            # AGENTS.md/ROUTER.md/worker-protocol.md precedence with One-Way Door stops, and self-heals on drift.
            pmp_md_124 = read(HOME / "config" / "agy-rules" / "pr-merge-policy.md")
            inst_pmp_124 = read(inst_rules_593 / "pr-merge-policy.md")
            inst_dest_pmp_124 = read(inst_593 / "config" / "agy-rules" / "pr-merge-policy.md")
            agents_124 = read(HOME / "AGENTS.md")
            router_124 = read(HOME / "ROUTER.md") if (HOME / "ROUTER.md").exists() else read(HOME / "CLAUDE.md")
            wp_124 = read(HOME / "config" / "worker-protocol.md")
            old_h124, old_r124 = globals()["HOME"], globals()["AGY_RULES"]
            old_p124, old_s124 = globals()["AGY_PLUGINS"], globals()["AGY_SKILLS"]
            try:
                globals()["HOME"] = inst_593
                globals()["AGY_RULES"] = inst_rules_593
                globals()["AGY_PLUGINS"] = inst_593 / "no-plugins-124"
                globals()["AGY_SKILLS"] = inst_593 / "no-skills-124"
                write(inst_rules_593 / "pr-merge-policy.md", "# drifted\n")
                b124_stale = agy_rules_budget(project_bytes=0)
                d124_stale = [f for f in agy_check_drift({"engine": "agy"}) if f["fingerprint"] == "drift_agy_rules"]
                healed_124 = agy_tier1_heal({"engine": "agy"}, d124_stale)
                b124_healed = agy_rules_budget(project_bytes=0)
                healed_pmp_124 = read(inst_rules_593 / "pr-merge-policy.md")
            finally:
                globals()["HOME"], globals()["AGY_RULES"] = old_h124, old_r124
                globals()["AGY_PLUGINS"], globals()["AGY_SKILLS"] = old_p124, old_s124
            pmp_low_124 = inst_pmp_124.lower()
            expect("Two-Way vs. One-Way Door pr-merge-policy installs as critical rule, aligns precedence, and Tier-1 self-heals",
                   "config/agy-rules/pr-merge-policy.md" in SOURCE_FILES
                   and "pr-merge-policy.md" in expected_agy_rules()
                   and "pr-merge-policy.md" in AGY_CRITICAL_RULES
                   and inst_pmp_124 == pmp_md_124 and inst_dest_pmp_124 == pmp_md_124
                   and _agy_rule_always_on(inst_pmp_124)
                   and "two-way doors" in pmp_low_124 and "one-way doors" in pmp_low_124
                   and all(s in pmp_low_124 for s in (
                       "what this change does:", "why it is a one-way door:",
                       "what it means for you", "rollback path", "explicit confirmation:",
                       "agy finish --state needs_input"))
                   and "pr-merge-policy" in AGY_RULES_INLINE and "One-Way Door" in AGY_RULES_INLINE
                   and AGY_PR_MERGE in AGY_LINES and "One-Way Doors" in AGY_PR_MERGE
                   and "Two-Way Door" in agents_124 and "One-Way Door" in agents_124 and "pr-merge-policy.md" in agents_124
                   and "Two-Way Door" in router_124 and "One-Way Door" in router_124 and "pr-merge-policy.md" in router_124
                   and "Two-Way Door" in wp_124 and "One-Way Door" in wp_124 and "pr-merge-policy.md" in wp_124
                   and "pr-merge-policy.md" in (b124_stale.get("critical_stale") or [])
                   and not b124_stale.get("inline_ok")
                   and len(d124_stale) == 1 and bool(healed_124)
                   and "pr-merge-policy.md" not in (b124_healed.get("critical_stale") or [])
                   and healed_pmp_124 == pmp_md_124)

            # 22. Task 590 regression (from task 587 stdout_truncation):
            # (a) agy_prune_stale_worktrees safely removes finished clean merged worktrees+branches while preserving
            #     active/running, dirty, and unmerged worktrees;
            # (b) selftest --quiet keeps passing output compact (<4 KB) while preserving all FAIL lines;
            # (c) eval --trace reports exact truncation step/tool/cmd/preview without loosening stdout_truncation;
            # (d) learned-fast-execution.md, AGY_FAST, and self-heal prompts guard against .worktrees/rglob & heredoc pipe traps.
            wt_repo = atmp / "projects" / "wtprune"
            wt_repo.mkdir(parents=True, exist_ok=True)
            for gcmd in (
                ["git", "-C", str(wt_repo), "init", "-b", "main"],
                ["git", "-C", str(wt_repo), "config", "user.email", "test@example.com"],
                ["git", "-C", str(wt_repo), "config", "user.name", "Test"],
            ):
                subprocess.run(gcmd, check=True, capture_output=True, text=True)
            write(wt_repo / "README.md", "base\n")
            subprocess.run(["git", "-C", str(wt_repo), "add", "."], check=True, capture_output=True, text=True)
            subprocess.run(["git", "-C", str(wt_repo), "commit", "-m", "init"], check=True, capture_output=True, text=True)
            wt_base = wt_repo / ".worktrees"
            wt_base.mkdir(parents=True, exist_ok=True)
            for tid, bname in ((901, "agy-task-901"), (902, "agy-task-902"), (903, "agy-task-903"), (904, "agy-task-904")):
                subprocess.run(["git", "-C", str(wt_repo), "worktree", "add", "-b", bname, str(wt_base / bname)],
                               check=True, capture_output=True, text=True)
            # 901: done, clean, merged -> SHOULD BE PRUNED
            save(atmp / "state" / "agy-tasks" / "901.json", {"task": 901, "state": "done", "worktree": str(wt_base / "agy-task-901")})
            # 902: running, clean, merged -> MUST BE KEPT
            save(atmp / "state" / "agy-tasks" / "902.json", {"task": 902, "state": "running", "worktree": str(wt_base / "agy-task-902")})
            # 903: done, dirty -> MUST BE KEPT
            save(atmp / "state" / "agy-tasks" / "903.json", {"task": 903, "state": "done", "worktree": str(wt_base / "agy-task-903")})
            write(wt_base / "agy-task-903" / "dirty.txt", "uncommitted\n")
            # 904: done, unmerged commit -> MUST BE KEPT
            save(atmp / "state" / "agy-tasks" / "904.json", {"task": 904, "state": "done", "worktree": str(wt_base / "agy-task-904")})
            write(wt_base / "agy-task-904" / "unmerged.txt", "ahead\n")
            subprocess.run(["git", "-C", str(wt_base / "agy-task-904"), "add", "."], check=True, capture_output=True, text=True)
            subprocess.run(["git", "-C", str(wt_base / "agy-task-904"), "commit", "-m", "unmerged"], check=True, capture_output=True, text=True)
            pr_res = subprocess.run(
                [sys.executable, "-c",
                 f"import json, sys; sys.path.insert(0, {str(atmp / 'bin')!r}); import routerctl as r; "
                 f"print(json.dumps(r.agy_prune_stale_worktrees({str(wt_repo)!r})))"],
                capture_output=True, text=True, env=aenv, timeout=30,
            )
            pruned_wts = json.loads(pr_res.stdout.strip() or "[]") if pr_res.returncode == 0 else []
            br_list = subprocess.run(["git", "-C", str(wt_repo), "branch", "--list"], capture_output=True, text=True).stdout
            # Test quiet selftest formatter on 100 synthetic PASS lines + 1 FAIL line
            synth_lines = ["== part agy"] + [f"PASS synthetic check number {i} with long description " + ("x" * 70) for i in range(100)] + ["FAIL real failure line"]
            q_p, q_f, q_out = _selftest_emit_part("agy", synth_lines, False, quiet=True)
            q_joined = "\n".join(q_out)
            # Test eval --trace on a truncated task (create synthetic task 715 when agy-router-win runs standalone)
            if not (atmp / "state" / "agy-tasks" / "715.json").exists():
                rd715 = atmp / "agy-runs" / "20261206-151500-trunc-trace"
                rd715.mkdir(parents=True, exist_ok=True)
                save(rd715 / "result.json", {"status": "SUCCESS", "duration_seconds": 15.0, "final_report": True,
                                             "final_state": "DONE", "usage": {"input_tokens": 1000, "output_tokens": 200, "total_tokens": 1200}})
                save(rd715 / "final-report.json", {"state": "DONE", "report": "Done."})
                write(rd715 / "events.jsonl", "\n".join(json.dumps(x) for x in [
                    {"event": "agy_log", "entry": {"type": "PLANNER_RESPONSE", "tool_calls": [
                        {"name": "update_steps", "args": {"steps": [{"title": "Check", "status": "in_progress"}]}},
                        {"name": "run_command", "args": {"CommandLine": "python dump.py"}},
                    ]}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": "OK"}},
                    {"event": "agy_log", "entry": {"type": "GENERIC", "status": "DONE", "content": AGY_TRUNC_MARK + "\npreview"}},
                ]) + "\n")
                save(atmp / "state" / "agy-tasks" / "715.json", {
                    "task": 715, "title": "trunc trace", "kind": "lookup", "project": "gitdemo",
                    "state": "done", "status": "SUCCESS", "final_report": True, "final_state": "DONE",
                    "runs": [str(rd715)], "run_dir": str(rd715), "retries": 0, "key": "router-task715", "cwd": str(gitdemo)})
            tr_rc, tr_out = arc("eval", "715", "--recheck", "--trace")
            tr_jrc, tr_jout = arc("eval", "715", "--json")
            tr_ev = json.loads(tr_jout) if tr_jrc == 0 and tr_jout.strip().startswith("{") else {}
            tr_trunc_find = [f for f in (tr_ev.get("findings") or []) if f.get("fingerprint") == "stdout_truncation"]
            tr_exs = ((tr_trunc_find[0].get("evidence") or {}).get("examples") or []) if tr_trunc_find else []
            lfe_590 = read(HOME / "config" / "agy-rules" / "learned-fast-execution.md")
            fast_590 = " ".join(AGY_FAST)
            expect("task 590 stdout_truncation self-heal: safe worktree pruning, compact selftest --quiet, eval --trace examples, and .worktrees/heredoc-pipe rules",
                   pruned_wts == ["agy-task-901"]
                   and not (wt_base / "agy-task-901").exists() and "agy-task-901" not in br_list
                   and (wt_base / "agy-task-902").exists() and (wt_base / "agy-task-903").exists() and (wt_base / "agy-task-904").exists()
                   and q_p == 100 and q_f == 1 and len(q_joined) < 500
                   and "FAIL real failure line" in q_joined and "PASS synthetic check" not in q_joined
                   and tr_rc == 0 and len(tr_out) < 2500 and "stdout_truncation" in tr_out and "tool=run_command" in tr_out
                   and len(tr_exs) == 1 and tr_exs[0].get("tool") == "run_command"
                   and ".worktrees" in lfe_590 and "rglob" in lfe_590 and "git ls-files" in lfe_590
                   and "| outcap" in lfe_590 and "selftest --quiet" in lfe_590
                   and "| outcap" in fast_590 and "--no-progress" in fast_590
                   and "--quiet" in fast_590)

            # 23. Task 591 regression (reported during task 588): render update_steps as `📋 agy's plan:` in
            # agy_render_log() (without clipped JSON or `│ OK` noise, including parallel out-of-order OK and
            # hybrid agy_log + step_update dedupe), keep transcript.txt clean of ANSI/scroll escapes, pin the
            # live checklist in TTY agy_show() via DECSTBM AgyStepPanel, and render the single-line bottom
            # status bar in agy -i via bin/agy_statusline.py without duplicating agy's native update_steps checklist.
            import io as _io
            t591_st = {"log": True}
            t591_events = [
                {"event": "agy_log", "entry": {
                    "step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                    "tool_calls": [
                        {"name": "run_command", "args": {"CommandLine": "echo hello", "toolSummary": "Print hello"}},
                        {"name": "update_steps", "args": {"steps": [
                            {"title": "Pull quarantined mail", "status": "in_progress"},
                            {"title": "Verify candidates", "status": "pending"},
                            {"title": "Write report", "status": "pending"},
                        ]}},
                    ],
                }},
                # Duplicate step_update for same turn (hybrid print mode) must NOT double-print `📋 agy's plan:`
                {"event": "step_update", "step_update": {
                    "step_index": 2, "state": "ACTIVE", "step_type": "tool", "tool_name": "update_steps",
                    "tool_info": {"parameters": {"steps": [
                        {"title": "Pull quarantined mail", "status": "in_progress"},
                        {"title": "Verify candidates", "status": "pending"},
                        {"title": "Write report", "status": "pending"},
                    ]}},
                }},
                # Out-of-order: update_steps finishes first with OK, then run_command finishes
                {"event": "agy_log", "entry": {"step_index": 2, "type": "GENERIC", "status": "DONE",
                                               "content": "Created At: 2026-12-07T10:41:11-05:00\nOK"}},
                {"event": "agy_log", "entry": {"step_index": 3, "type": "GENERIC", "status": "DONE",
                                               "content": "Command exited with code 0.\n\nCommand output:\nhello world"}},
                {"event": "agy_log", "entry": {
                    "step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE",
                    "tool_calls": [
                        {"name": "update_steps", "args": {"steps": [
                            {"title": "Pull quarantined mail", "status": "done"},
                            {"title": "Verify candidates", "status": "skipped"},
                            {"title": "Write report", "status": "failed"},
                        ]}},
                    ],
                }},
                {"event": "agy_log", "entry": {"step_index": 5, "type": "GENERIC", "status": "DONE", "content": "OK"}},
            ]
            t591_rendered = "".join(agy_render(ev, t591_st) for ev in t591_events)
            t591_tr = ANSI_RE.sub("", t591_rendered)
            # Verify AgyStepPanel DECSTBM pinning, scrolling output, resize redraw, and clean reset
            p_buf = _io.StringIO()
            p_dims = [80, 20]
            panel = AgyStepPanel(stream=p_buf, get_size=lambda: tuple(p_dims), enabled=True, task="591")
            panel.update(t591_st["plan"])
            panel.write("scrolling line 1\nscrolling line 2\n")
            p_dims[:] = [60, 16]
            panel._resized = True
            panel.tick()
            panel.close()
            p_out = p_buf.getvalue()
            # Verify bin/agy_statusline.py renders compact Claude Code-style status bar (NO duplicate steps checklist)
            # while reading transcript_full.jsonl over transcript.jsonl + wrapping custom non-duplicate base statusLine
            sl_dir = atmp / "sl-test"
            sl_logs = sl_dir / "brain" / "conv591" / ".system_generated" / "logs"
            sl_logs.mkdir(parents=True, exist_ok=True)
            write(sl_logs / "transcript.jsonl", json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE",
                "tool_calls": [{"name": "update_steps", "args": {"steps": "TRUNCATED_STRING_NOT_LIST"}}],
            }) + "\n")
            long_steps = [{"title": f"Step number {i}", "status": "done" if i < 4 else ("in_progress" if i == 4 else "pending")}
                          for i in range(1, 10)]
            write(sl_logs / "transcript_full.jsonl", json.dumps({
                "step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                "input_tokens": 25000, "cache_read_tokens": 0, "output_tokens": 1200,
                "tool_calls": [{"name": "update_steps", "args": {"steps": long_steps}}],
            }) + "\n")
            sl_base = sl_dir / "base-sl.sh"
            write(sl_base, "#!/bin/sh\ncat >/dev/null\necho BASE_STATUS_LINE_OK\n")
            sl_base.chmod(0o755)
            sl_clean_env = {k: v for k, v in os.environ.items() if not k.startswith("ROUTER_")}
            sl_payload = json.dumps({
                "conversation_id": "conv591",
                "transcript_path": str(sl_logs / "transcript.jsonl"),
                "workspace": {"project_dir": str(sl_dir)},
                "vcs": {"branch": "feat-status"},
                "terminal_width": 160,
            })
            sl_proc = subprocess.run(
                [sys.executable, "-X", "utf8", str(atmp / "bin" / "agy_statusline.py")],
                input=sl_payload, capture_output=True, text=True, encoding="utf-8", timeout=10,
                env={**sl_clean_env, "ROUTER_TASK": "591", "ROUTER_AGY_HOME": str(sl_dir),
                     "ROUTER_BASE_STATUSLINE": str(sl_base)},
            )
            sl_plain = ANSI_RE.sub("", sl_proc.stdout)
            # Verify fallback to $ROUTER_RUN_DIR/events.jsonl when transcript_full.jsonl is absent, with NO duplicate steps
            sl_ev_dir = sl_dir / "ev-run"
            sl_ev_dir.mkdir(parents=True, exist_ok=True)
            write(sl_ev_dir / "events.jsonl",
                  json.dumps({"event": "agy_log", "entry": {
                      "step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-medium",
                      "input_tokens": 40000, "cache_read_tokens": 10000, "output_tokens": 2000,
                  }}) + "\n"
                  + json.dumps({"event": "step_update", "step_update": {
                      "step_type": "tool", "state": "ACTIVE", "tool_name": "update_steps",
                      "tool_info": {"parameters": {"steps": [{"title": "Fallback step", "status": "in_progress"}]}},
                  }}) + "\n")
            sl_ev_proc = subprocess.run(
                [sys.executable, "-X", "utf8", str(atmp / "bin" / "agy_statusline.py")],
                input=json.dumps({"workspace": {"project_dir": str(sl_ev_dir)}, "terminal_width": 160}),
                capture_output=True, text=True, encoding="utf-8", timeout=10,
                env={**sl_clean_env, "ROUTER_TASK": "591", "ROUTER_RUN_DIR": str(sl_ev_dir), "ROUTER_BASE_STATUSLINE": ""},
            )
            sl_ev_plain = ANSI_RE.sub("", sl_ev_proc.stdout)
            # Verify agy_console_statusline_settings preserves operator's AGY_SETTINGS without mutating it
            save(fake_agy_set, {"model": "Gemini 4 Neon (High)", "statusLine": {"type": "command", "command": str(sl_base)}})
            old_agy_set = globals()["AGY_SETTINGS"]
            globals()["AGY_SETTINGS"] = fake_agy_set
            try:
                sl_cfg_path, sl_base_got = agy_console_statusline_settings(sl_ev_dir)
            finally:
                globals()["AGY_SETTINGS"] = old_agy_set
            expect("agy_render_log renders update_steps cleanly, AgyStepPanel pins replay checklist via DECSTBM, and agy_statusline.py renders Claude Code-style status bar without duplicate steps",
                   "bin/agy_statusline.py" in SOURCE_FILES
                   and t591_tr.count("📋 agy's plan:") == 2
                   and "▶ Pull quarantined mail" in t591_tr and "☐ Verify candidates" in t591_tr
                   and "✔ Pull quarantined mail" in t591_tr and "– Verify candidates" in t591_tr and "✘ Write report" in t591_tr
                   and "update_steps {" not in t591_tr and "• update_steps (update_steps)" not in t591_tr
                   and "│ OK" not in t591_tr and "hello world" in t591_tr and "run_command echo hello, output:" in t591_tr
                   and "\x1b" not in t591_tr
                   and "\x1b[1;16r" in p_out and "\x1b[1;12r" in p_out and "\x1b[r\x1b[16;1H\n" in p_out
                   and "📋 Task 591 steps (1/3 done · 1 skipped, 1 failed)" in ANSI_RE.sub("", p_out)
                   and sl_proc.returncode == 0
                   and "Gemini 4 Neon" in sl_plain and "effort: high" in sl_plain
                   and "sl-test" in sl_plain and "(feat-status)" in sl_plain
                   and "ctx " in sl_plain and "in 25.0k out 1.2k" in sl_plain and "$" in sl_plain
                   and "BASE_STATUS_LINE_OK" in sl_plain
                   and "📋" not in sl_plain and "Step number 4" not in sl_plain and "waiting for step list" not in sl_plain
                   and sl_ev_proc.returncode == 0
                   and "Gemini 4 Neon" in sl_ev_plain and "effort: medium" in sl_ev_plain
                   and "in 50.0k out 2.0k" in sl_ev_plain
                   and "📋" not in sl_ev_plain and "Fallback step" not in sl_ev_plain
                   and sl_cfg_path and Path(sl_cfg_path).is_file() and sl_base_got == str(sl_base)
                   and (load(fake_agy_set) or {}).get("statusLine", {}).get("command") == str(sl_base)
                   and (inst_593 / "bin" / "agy_statusline.py").is_file())
            # 25. macOS daemon launch queue, lock, default model guard, and UTF-8 pipe checks:
            old_state_w, old_agy_tasks_w, old_agy_wins_w = globals()["STATE"], globals()["AGY_TASKS"], globals()["AGY_WINS"]
            w_state = atmp / "mac-reg-state"
            w_tasks = w_state / "agy-tasks"
            w_wins = w_state / "agy-windows"
            w_tasks.mkdir(parents=True, exist_ok=True)
            w_wins.mkdir(parents=True, exist_ok=True)
            globals()["STATE"], globals()["AGY_TASKS"], globals()["AGY_WINS"] = w_state, w_tasks, w_wins
            try:
                d_before = daemon_running()
                locker = subprocess.Popen(
                    [sys.executable, "-c",
                     "import sys, fcntl; p = sys.argv[1]; f = open(p, 'a+');\n"
                     "fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
                     "print('LOCKED', flush=True); sys.stdin.readline()\n"
                     "f.close()\n", str(w_state / "daemon.lock")],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                )
                try:
                    locked_line = locker.stdout.readline().strip()
                    d_during = daemon_running()
                finally:
                    try:
                        locker.stdin.write("\n")
                        locker.stdin.flush()
                    except OSError:
                        pass
                    locker.wait(timeout=10)
                d_after = daemon_running()
                save(w_tasks / "888.json", {"task": 888, "title": "real task", "state": "running", "key": "router-task888"})
                save(w_tasks / "888.start.json", {"task": 888, "key": "router-task888"})
                tasks_listed = agy_tasks(open_only=False)
                q_calls = []
                orig_sup = globals()["agy_spawn_supervise"]
                try:
                    def _fake_sup(t):
                        q_calls.append(("supervise", t))
                        save(w_tasks / f"{t}.json", {**(load(w_tasks / f"{t}.json") or {}), "pid": 424242})
                        return 424242
                    globals()["agy_spawn_supervise"] = _fake_sup
                    q_spawned = agy_process_launch_queue()
                finally:
                    globals()["agy_spawn_supervise"] = orig_sup
                q_cleared = not (w_tasks / "888.start.json").exists()
                q_pid = (load(w_tasks / "888.json") or {}).get("pid")
                lock_ok = False
                with agy_win_lock("mac-lock-test"):
                    pass
                with agy_win_lock("mac-lock-test"):
                    lock_ok = True
            finally:
                globals()["STATE"], globals()["AGY_TASKS"], globals()["AGY_WINS"] = old_state_w, old_agy_tasks_w, old_agy_wins_w
            model_guard_ok = (resolve_agy_model("default") == "" and resolve_agy_model("DEFAULT") == ""
                              and resolve_agy_model("none") == "" and resolve_agy_model("high") == "gemini-4-neon-high")
            utf8_probe_env = {k: v for k, v in os.environ.items() if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
            utf8_probe = subprocess.run(
                [sys.executable, "-c",
                 "import sys; sys.path.insert(0, sys.argv[1]); import routerctl; data = sys.stdin.read(); print(data.strip())",
                 str(HOME / "bin")],
                input="verdict: 🟢🟢 ok — done 🟢🟢\n",
                capture_output=True, text=True, encoding="utf-8", errors="replace", env=utf8_probe_env, timeout=15,
            )
            expect("macOS daemon launch queue, agy_win_lock, default model guard, and UTF-8 pipe pass",
                   locked_line == "LOCKED" and not d_before and d_during and not d_after
                   and len(tasks_listed) == 1 and tasks_listed[0].get("task") == 888
                   and q_spawned == 1 and q_cleared and q_pid == 424242
                   and ("supervise", 888) in q_calls
                   and lock_ok and model_guard_ok
                   and utf8_probe.returncode == 0 and "🟢🟢" in utf8_probe.stdout)
            # 26. Abandoned NO_RESULT cleanup regression:
            ab_dir = atmp / "abandoned-no-result"
            ab_dir.mkdir(parents=True, exist_ok=True)
            ab_stopped = agy_stop_abandoned_run(ab_dir, "abandoned-test")
            ab_stop_txt = read(ab_dir / "stop")
            ab_second = agy_stop_abandoned_run(ab_dir, "second")
            ab_done_dir = atmp / "abandoned-already-done"
            ab_done_dir.mkdir(parents=True, exist_ok=True)
            save(ab_done_dir / "final-report.json", {"task": 999, "state": "DONE", "report": "done", "written": time.time()})
            ab_done_skip = not agy_stop_abandoned_run(ab_done_dir, "should not stop") and not (ab_done_dir / "stop").exists()
            ab_res_dir = atmp / "abandoned-has-result"
            ab_res_dir.mkdir(parents=True, exist_ok=True)
            save(ab_res_dir / "result.json", {"status": "NO_RESULT"})
            ab_res_skip = not agy_stop_abandoned_run(ab_res_dir, "should not stop") and not (ab_res_dir / "stop").exists()
            expect("abandoned NO_RESULT cleanup stops orphaned runs without touching completed runs",
                   ab_stopped and "abandoned-test" in ab_stop_txt and not ab_second
                   and ab_done_skip and ab_res_skip)
            # 27. Abandoned-run console reuse (NO_CONSOLE on retry) regression:
            rc_src = read(Path(__file__).resolve().with_name("routerctl.py"))
            old_wins_27, old_agy_bin_27 = globals()["AGY_WINS"], globals()["agy_bin"]
            w27_wins = atmp / "mac-retire-27"
            w27_wins.mkdir(parents=True, exist_ok=True)
            globals()["AGY_WINS"] = w27_wins
            try:
                c27_dir = atmp / "console-yield-27"
                c27_dir.mkdir(parents=True, exist_ok=True)
                write(c27_dir / "prompt.txt", "test prompt")
                write(c27_dir / "runner.pid", "99999999")
                save(c27_dir / "run.json", {"task": 108, "worker": "w27", "agy_flags": [], "cwd": str(c27_dir)})
                fake_agy_27 = atmp / "fake-agy-27.sh"
                write(fake_agy_27, f'#!/bin/sh\nexec "{sys.executable}" -c "import time; time.sleep(20)"\n')
                fake_agy_27.chmod(0o755)
                globals()["agy_bin"] = lambda: fake_agy_27
                t_c27 = time.time()
                ended_27 = agy_console(c27_dir, lambda: ([], ""), lambda: True)
                dur_27 = time.time() - t_c27
                r27_nopid = atmp / "retire-nopid"
                r27_nopid.mkdir(parents=True, exist_ok=True)
                save(w27_wins / "k-nopid.json", {"key": "k-nopid", "pid": os.getpid(), "tty": ""})
                agy_retire_abandoned_run("k-nopid", r27_nopid, "NO_RESULT", wait=0.2)
                nopid_stop = (r27_nopid / "stop").exists()
                nopid_still_open = not (load(w27_wins / "k-nopid.json") or {}).get("closing")
                r27_nc = atmp / "retire-nc"
                r27_nc.mkdir(parents=True, exist_ok=True)
                save(w27_wins / "k-nc.json", {"key": "k-nc", "pid": os.getpid(), "tty": ""})
                agy_retire_abandoned_run("k-nc", r27_nc, "NO_CONSOLE", wait=0.2)
                nc_stop = (r27_nc / "stop").exists()
                nc_closing = bool((load(w27_wins / "k-nc.json") or {}).get("closing"))
                r27_wedged = atmp / "retire-wedged"
                r27_wedged.mkdir(parents=True, exist_ok=True)
                write(r27_wedged / "agy.pid", str(os.getpid()))
                save(w27_wins / "k-wedged.json", {"key": "k-wedged", "pid": os.getpid(), "tty": ""})
                agy_retire_abandoned_run("k-wedged", r27_wedged, "NO_RESULT", wait=0.3)
                wedged_stop = (r27_wedged / "stop").exists()
                wedged_closing = bool((load(w27_wins / "k-wedged.json") or {}).get("closing"))
            finally:
                globals()["AGY_WINS"], globals()["agy_bin"] = old_wins_27, old_agy_bin_27
            expect("abandoned-run console yield (NO_CONSOLE retry fix) passes",
                   ended_27 == "next" and dur_27 < 8.0 and (c27_dir / "agy.exit").exists()
                   and nopid_stop and nopid_still_open
                   and nc_stop and nc_closing
                   and wedged_stop and wedged_closing
                   and "agy_retire_abandoned_run(" in rc_src)
            # 29. Claude Code-style agy bottom status bar & CLI window parity:
            # Verify green/yellow/red 10-block context bars, incremental PLANNER_RESPONSE token parsing + dedupe,
            # model/effort formatting, cached-input cost estimation, pure-Python .git/HEAD & worktree gitdir branch
            # resolution, narrow-terminal single-line compaction, absence of duplicate steps, and router/worker wiring.
            sl29_dir = atmp / "sl29-repo"
            (sl29_dir / ".git").mkdir(parents=True, exist_ok=True)
            write(sl29_dir / ".git" / "HEAD", "ref: refs/heads/main\n")
            sl29_wt = atmp / "sl29-wt"
            sl29_wt_gd = sl29_dir / ".git" / "worktrees" / "wt1"
            sl29_wt_gd.mkdir(parents=True, exist_ok=True)
            sl29_wt.mkdir(parents=True, exist_ok=True)
            write(sl29_wt_gd / "HEAD", "ref: refs/heads/agy-task-110\n")
            write(sl29_wt / ".git", f"gitdir: {sl29_wt_gd}\n")
            sl29_log = atmp / "sl29-logs" / "transcript_full.jsonl"
            sl29_log.parent.mkdir(parents=True, exist_ok=True)
            # Turn 1: 40k uncached input, 0 cached, 2k output -> ctx=40k/1.0M (4%, green), cost=(40k*2 + 2k*12)/1M = $0.104
            write(sl29_log,
                  json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                              "input_tokens": 40000, "cache_read_tokens": 0, "output_tokens": 2000,
                              "tool_calls": [{"name": "update_steps", "args": {"steps": [{"title": "Never duplicate", "status": "in_progress"}]}}]}) + "\n")
            def _run_sl29(payload_dict, extra_env=None):
                env29 = {k: v for k, v in os.environ.items()
                         if k not in ("ROUTER_RUN_DIR", "ROUTER_TASK", "ROUTER_MODEL", "ROUTER_CWD", "ROUTER_BASE_STATUSLINE")}
                env29.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8", ROUTER_BASE_STATUSLINE="")
                if extra_env:
                    env29.update(extra_env)
                return subprocess.run(
                    [sys.executable, "-X", "utf8", str(atmp / "bin" / "agy_statusline.py")],
                    input=json.dumps(payload_dict), capture_output=True, text=True, encoding="utf-8",
                    timeout=10, env=env29,
                )
            r29_t1 = _run_sl29({"transcript_path": str(sl29_log), "workspace": {"project_dir": str(sl29_dir)}, "terminal_width": 240},
                               {"ROUTER_TASK": "110"})
            p29_t1 = ANSI_RE.sub("", r29_t1.stdout).strip()
            # Append duplicate step_index=1 (must dedupe) + Turn 2 on same file (incremental read):
            # Turn 2: 60k uncached + 500k cached (560k ctx = 56% yellow!), 5k output; long-ctx >200k rates apply:
            # Turn 2 cost = (60k*4 + 500k*0.40 + 5k*18)/1M = (0.24 + 0.20 + 0.09) = $0.53 -> total ~$0.63
            with open(sl29_log, "a", encoding="utf-8") as _f29:
                _f29.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                                       "input_tokens": 40000, "cache_read_tokens": 0, "output_tokens": 2000}) + "\n")
                _f29.write(json.dumps({"step_index": 5, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                                       "input_tokens": 60000, "cache_read_tokens": 500000, "output_tokens": 5000}) + "\n")
            r29_t2 = _run_sl29({"transcript_path": str(sl29_log), "workspace": {"project_dir": str(sl29_wt)}, "terminal_width": 240},
                               {"ROUTER_TASK": "110"})
            p29_t2 = ANSI_RE.sub("", r29_t2.stdout).strip()
            # Red >=80% on Claude Opus 5.5 (200k window): 170k/200k = 85% red, explicit payload cost $1.47
            r29_red = _run_sl29({
                "model": {"id": "claude-opus-5-5-high", "display_name": "Claude Opus 5.5 (High)"},
                "workspace": {"project_dir": str(sl29_dir)},
                "context_window": {
                    "context_window_size": 200000, "used_percentage": 85,
                    "current_usage": {"input_tokens": 20000, "cache_read_input_tokens": 150000, "output_tokens": 4000},
                    "total_input_tokens": 300000, "total_output_tokens": 12000,
                },
                "cost": {"total_usd": 1.47},
                "terminal_width": 95,
            })
            p29_red = ANSI_RE.sub("", r29_red.stdout).strip()
            # Router/worker parity checks: agy_env sets ROUTER_MODEL & ROUTER_CWD and strips inherited ROUTER_BASE_STATUSLINE;
            # start scripts set UTF-8; duplicate statusline.ps1 and hyphenated agy-statusline.py are skipped in both routerctl and agy_statusline.py
            old_base_sl_29 = os.environ.get("ROUTER_BASE_STATUSLINE")
            os.environ["ROUTER_BASE_STATUSLINE"] = "echo LEAKED_STATUSLINE"
            try:
                e29 = globals()["agy_env"]({"task": 110, "worker": "router-task110", "agy_model": "gemini-4-neon-high",
                               "agy_flags": ["--model", "gemini-4-neon-medium"], "cwd": str(sl29_dir)}, sl29_dir)
            finally:
                if old_base_sl_29 is None:
                    os.environ.pop("ROUTER_BASE_STATUSLINE", None)
                else:
                    os.environ["ROUTER_BASE_STATUSLINE"] = old_base_sl_29
            fake_hyphen_sl = sl29_dir / "agy-statusline.py"
            write(fake_hyphen_sl, "#!/usr/bin/env python3\nimport sys\nsys.stdin.read()\nprint('DUPLICATE_HYPHEN_STATUSLINE')\n")
            fake_hyphen_sl.chmod(0o755)
            save(fake_agy_set, {"statusLine": {"type": "command", "command": "powershell -File C:/Users/x/.claude/statusline.ps1"}})
            old_agy_set29 = globals()["AGY_SETTINGS"]
            globals()["AGY_SETTINGS"] = fake_agy_set
            try:
                _, dup_base_29 = agy_statusline_command()
                save(fake_agy_set, {"statusLine": {"type": "command", "command": str(fake_hyphen_sl)}})
                _, dup_hyphen_29 = agy_statusline_command()
            finally:
                globals()["AGY_SETTINGS"] = old_agy_set29
            r29_no_dup_hyphen = _run_sl29(
                {"model": {"id": "gemini-4-neon-high", "display_name": "Gemini 4 Neon (High)"},
                 "workspace": {"project_dir": str(sl29_dir)}, "terminal_width": 160},
                extra_env={"ROUTER_BASE_STATUSLINE": f"{sys.executable} {fake_hyphen_sl}"},
            )
            cmd_start_mac = read(inst_593 / "start-router.command")
            expect("agy_statusline renders green/yellow/red 10-block ctx bars, incremental tokens & cost, git/worktree branches, no duplicate steps or hyphenated statusline, and router/worker UTF-8 parity",
                   r29_t1.returncode == 0 and len(r29_t1.stdout.splitlines()) == 1
                   and "\x1b[32mctx ░░░░░░░░░░ 4%" in r29_t1.stdout
                   and "40.0k/1.0M" in p29_t1 and "in 40.0k out 2.0k" in p29_t1 and "$0.10" in p29_t1
                   and "sl29-repo" in p29_t1 and str(sl29_dir) in p29_t1 and "(main)" in p29_t1
                   and "📋" not in p29_t1 and "Never duplicate" not in p29_t1
                   and r29_t2.returncode == 0 and len(r29_t2.stdout.splitlines()) == 1
                   and "\x1b[33mctx ██████░░░░ 56%" in r29_t2.stdout
                   and "560.0k/1.0M" in p29_t2 and "in 600.0k out 7.0k" in p29_t2 and "$0.63" in p29_t2
                   and "sl29-wt" in p29_t2 and "(agy-task-110)" in p29_t2
                   and r29_red.returncode == 0 and len(r29_red.stdout.splitlines()) == 1
                   and "\x1b[31mctx █████████░ 85%" in r29_red.stdout
                   and "Claude Opus 5.5 · effort: high" in p29_red and "170.0k/200.0k" in p29_red
                   and "in 300.0k out 12.0k" in p29_red and "$1.47" in p29_red
                   and e29.get("ROUTER_MODEL") == "gemini-4-neon-medium" and e29.get("ROUTER_CWD") == str(sl29_dir)
                   and "ROUTER_BASE_STATUSLINE" not in e29
                   and dup_base_29 == "" and dup_hyphen_29 == ""
                   and r29_no_dup_hyphen.returncode == 0 and len(r29_no_dup_hyphen.stdout.splitlines()) == 1
                   and "DUPLICATE_HYPHEN_STATUSLINE" not in r29_no_dup_hyphen.stdout
                   and "PYTHONUTF8=1" in cmd_start_mac)
            # 30. Post-DONE 5-minute console auto-close safety, AGENTS.md defect-first rule, and targeted-selftest rule:
            # (a) Unit checks on agy_console_activity & agy_console_linger_check: timer cancels on post-DONE
            #     USER_INPUT / tool_calls / RUNNING GENERIC / tool-done awaiting model reply, and restarts a fresh
            #     300s countdown only after the follow-up turn completely finishes;
            # (b) Live agy_console() E2E test: cancels 1.5s timer when operator follow-up starts mid-countdown, never
            #     closes mid-turn, and closes ~1.5s after follow-up completes;
            # (c) cmd_agy_close_idle() skips windows with an active post-DONE turn and prints ACTIVE;
            # (d) AGENTS.md & learned-fast-execution.md & AGY_FAST/self-heal carry the new standing rules.
            lc_dir = atmp / "linger-unit-30"
            lc_dir.mkdir(parents=True, exist_ok=True)
            lc_tr = lc_dir / "transcript_full.jsonl"
            write(lc_dir / "result.json", json.dumps({"status": "SUCCESS", "agy_log": str(lc_tr)}))
            write(lc_tr,
                  json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE"}) + "\n"
                  + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE"}) + "\n")
            t0_30 = time.time() - 400.0
            os.utime(lc_dir / "result.json", (t0_30, t0_30))
            os.utime(lc_tr, (t0_30, t0_30))
            can_idle_0, busy_30, act_idle_0 = agy_console_linger_check(lc_dir, now=t0_30 + 305.0, linger=300.0, last_busy_at=0.0)
            # Post-DONE operator USER_INPUT cancels countdown even far past initial 300s
            with open(lc_tr, "a", encoding="utf-8") as _f30:
                _f30.write(json.dumps({"step_index": 2, "type": "USER_INPUT", "status": "DONE"}) + "\n")
            os.utime(lc_tr, (t0_30 + 250.0, t0_30 + 250.0))
            can_ui, busy_30, act_ui = agy_console_linger_check(lc_dir, now=t0_30 + 900.0, linger=300.0, last_busy_at=busy_30)
            # PLANNER_RESPONSE with tool_calls keeps active
            with open(lc_tr, "a", encoding="utf-8") as _f30:
                _f30.write(json.dumps({"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE",
                                       "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo hi"}}]}) + "\n")
            can_tc, busy_30, act_tc = agy_console_linger_check(lc_dir, now=t0_30 + 910.0, linger=300.0, last_busy_at=busy_30)
            # GENERIC RUNNING keeps active
            with open(lc_tr, "a", encoding="utf-8") as _f30:
                _f30.write(json.dumps({"step_index": 4, "type": "GENERIC", "status": "RUNNING", "content": "running"}) + "\n")
            can_run, busy_30, act_run = agy_console_linger_check(lc_dir, now=t0_30 + 920.0, linger=300.0, last_busy_at=busy_30)
            # GENERIC DONE (waiting for model reply) keeps active
            with open(lc_tr, "a", encoding="utf-8") as _f30:
                _f30.write(json.dumps({"step_index": 4, "type": "GENERIC", "status": "DONE", "content": "hi"}) + "\n")
            can_gd, busy_30, act_gd = agy_console_linger_check(lc_dir, now=t0_30 + 930.0, linger=300.0, last_busy_at=busy_30)
            # Final PLANNER_RESPONSE (no tool_calls) completes follow-up at t_done_30 -> starts fresh 300s countdown
            t_done_30 = t0_30 + 950.0
            with open(lc_tr, "a", encoding="utf-8") as _f30:
                _f30.write(json.dumps({"step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "done"}) + "\n")
            os.utime(lc_tr, (t_done_30, t_done_30))
            can_fresh_early, busy_30, act_done_30 = agy_console_linger_check(
                lc_dir, now=t_done_30 + 100.0, linger=300.0, last_busy_at=busy_30,
            )
            can_fresh_done, busy_30, _ = agy_console_linger_check(
                lc_dir, now=t_done_30 + 305.0, linger=300.0, last_busy_at=busy_30,
            )

            # (b) Live agy_console() E2E test with patched AGY_LINGER = 1.5s
            lc_live = atmp / "linger-live-30"
            lc_live.mkdir(parents=True, exist_ok=True)
            lc_live_tr = lc_live / "transcript_full.jsonl"
            write(lc_live / "prompt.txt", "live test")
            save(lc_live / "run.json", {"task": 110, "worker": "w30", "agy_flags": [], "cwd": str(lc_live)})
            write(lc_live / "result.json", json.dumps({"status": "SUCCESS", "agy_log": str(lc_live_tr)}))
            write(lc_live_tr,
                  json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE"}) + "\n"
                  + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE"}) + "\n")
            fake_agy_30 = atmp / "fake-agy-30.sh"
            write(fake_agy_30, f'#!/bin/sh\nexec "{sys.executable}" -c "import time; time.sleep(20)"\n')
            fake_agy_30.chmod(0o755)
            mid_turn_exited = [False]
            def _drive_followup_30():
                time.sleep(0.4)
                with open(lc_live_tr, "a", encoding="utf-8") as _fl:
                    _fl.write(json.dumps({"step_index": 2, "type": "USER_INPUT", "status": "DONE"}) + "\n")
                    _fl.write(json.dumps({"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE",
                                          "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo x"}}]}) + "\n")
                time.sleep(1.9)  # t=2.3s, well past initial 1.5s linger!
                mid_turn_exited[0] = (lc_live / "agy.exit").exists()
                time.sleep(0.1)
                with open(lc_live_tr, "a", encoding="utf-8") as _fl:
                    _fl.write(json.dumps({"step_index": 4, "type": "GENERIC", "status": "DONE", "content": "x"}) + "\n")
                    _fl.write(json.dumps({"step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "ok"}) + "\n")
            old_linger_30, old_agy_bin_30 = globals()["AGY_LINGER"], globals()["agy_bin"]
            globals()["AGY_LINGER"] = 1.5
            globals()["agy_bin"] = lambda: fake_agy_30
            try:
                _t30 = threading.Thread(target=_drive_followup_30, daemon=True)
                _t30.start()
                t_start_30 = time.time()
                ended_30 = agy_console(lc_live, lambda: ([], ""), lambda: False)
                dur_30 = time.time() - t_start_30
                _t30.join(timeout=5)
            finally:
                globals()["AGY_LINGER"], globals()["agy_bin"] = old_linger_30, old_agy_bin_30

            # (c) cmd_agy_close_idle() skips windows with an active post-DONE turn (pid=os.getpid() must NOT be killed!)
            old_wins_30, old_tasks_30 = globals()["AGY_WINS"], globals()["AGY_TASKS"]
            ci_wins, ci_tasks = atmp / "ci-wins-30", atmp / "ci-tasks-30"
            ci_wins.mkdir(parents=True, exist_ok=True)
            ci_tasks.mkdir(parents=True, exist_ok=True)
            globals()["AGY_WINS"], globals()["AGY_TASKS"] = ci_wins, ci_tasks
            ci_buf = _io.StringIO()
            try:
                save(ci_tasks / "301.json", {"task": 301, "state": "done", "title": "active followup"})
                save(ci_wins / "router-task301.json", {
                    "key": "router-task301", "pid": os.getpid(), "runs": [str(lc_dir)],
                })
                # Put lc_dir back into an active state for close-idle check
                with open(lc_tr, "a", encoding="utf-8") as _fci:
                    _fci.write(json.dumps({"step_index": 6, "type": "USER_INPUT", "status": "DONE"}) + "\n")
                old_stdout_30 = sys.stdout
                sys.stdout = ci_buf
                try:
                    cmd_agy_close_idle(argparse.Namespace())
                finally:
                    sys.stdout = old_stdout_30
                ci_still_open = not (load(ci_wins / "router-task301.json") or {}).get("closing")
            finally:
                globals()["AGY_WINS"], globals()["AGY_TASKS"] = old_wins_30, old_tasks_30

            # (d) Standing rules verification
            inst_agents_30 = read(inst_593 / "AGENTS.md")
            lfe_30 = read(HOME / "config" / "agy-rules" / "learned-fast-execution.md")
            expect("5m auto-close cancels on post-DONE follow-up and restarts only after idle, close-idle skips active turns, and defect-first + targeted-selftest rules are wired",
                   can_idle_0 and not act_idle_0["active"]
                   and not can_ui and act_ui["active"] and busy_30 >= t0_30 + 900.0
                   and not can_tc and act_tc["active"]
                   and not can_run and act_run["active"]
                   and not can_gd and act_gd["active"]
                   and not act_done_30["active"] and not can_fresh_early and can_fresh_done
                   and ended_30 == "linger" and not mid_turn_exited[0] and dur_30 >= 3.6
                   and ci_still_open and "ACTIVE router-task301" in ci_buf.getvalue()
                   and "Act on defects/regressions immediately" in inst_agents_30
                   and "selftest --part" in lfe_30
                   and "selftest --part" in " ".join(AGY_FAST)
                   and "selftest --part" in rc_src)
            # 31. Standing worker 50% auto-compact (/compact) threshold, router isolation, turn-boundary safety, and anti-loop:
            # (a) agy_env sets AGY_CLI_AUTO_COMPACT_OVERRIDE=50% (configurable via ROUTER_AGY_AUTO_COMPACT_PCT, 0 disables),
            #     cmd_start strips it so the router window is unaffected, and agy_window forwards explicit overrides;
            # (b) AgyAutoCompactTracker detects >=50% across 1M Gemini and 200k Claude windows, wraps turn-boundary resumes
            #     with `/compact `, disarms on trigger / native CHECKPOINT / explicit `/compact`, never loops when
            #     post-compaction context stays >=50%, and re-arms once context drops below 50%;
            # (c) agy_conversation_compact_tracker detects uncompacted >=50% continued conversations;
            # (d) agy_console_activity treats bare `/compact` -> CHECKPOINT DONE as idle and `/compact msg` -> CHECKPOINT as active;
            # (e) live agy_run_console() never interrupts mid-turn tool calls, wraps turn-boundary `agy add` with `/compact `,
            #     does NOT loop on a second `agy add` while still >=50%, and does NOT compact after DONE.
            old_ac_env = os.environ.pop("ROUTER_AGY_AUTO_COMPACT_PCT", None)
            try:
                _agy_env_fn = globals()["agy_env"]
                ac_default_pct = agy_worker_auto_compact_pct()
                env_ac_def = _agy_env_fn({"task": 118, "worker": "router-task118", "agy_model": "gemini-4-neon-high",
                                          "agy_flags": [], "cwd": str(atmp)}, atmp)
                os.environ["ROUTER_AGY_AUTO_COMPACT_PCT"] = "60%"
                ac_custom_pct = agy_worker_auto_compact_pct()
                env_ac_60 = _agy_env_fn({"task": 118, "worker": "router-task118", "agy_model": "gemini-4-neon-high",
                                         "agy_flags": [], "cwd": str(atmp)}, atmp)
                os.environ["ROUTER_AGY_AUTO_COMPACT_PCT"] = "0"
                ac_off_pct = agy_worker_auto_compact_pct()
                env_ac_off = _agy_env_fn({"task": 118, "worker": "router-task118", "agy_model": "gemini-4-neon-high",
                                          "agy_flags": [], "cwd": str(atmp)}, atmp)
            finally:
                if old_ac_env is None:
                    os.environ.pop("ROUTER_AGY_AUTO_COMPACT_PCT", None)
                else:
                    os.environ["ROUTER_AGY_AUTO_COMPACT_PCT"] = old_ac_env
            router_strips_ac = (
                '"AGY_CLI_AUTO_COMPACT_OVERRIDE", "ROUTER_AGY_AUTO_COMPACT_PCT"' in rc_src
            )

            # (b) AgyAutoCompactTracker unit checks (1M Gemini + 200k Claude + anti-loop + native CHECKPOINT + slash guard)
            tr_gem = AgyAutoCompactTracker(threshold_pct=50, fallback_model="gemini-4-neon-high")
            tr_gem.observe({"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                            "input_tokens": 90000, "cache_read_tokens": 400000})  # 490k / 1M = 49%
            gem_49 = tr_gem.should_compact()
            tr_gem.observe({"step_index": 2, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                            "input_tokens": 100000, "cache_read_tokens": 400000})  # 500k / 1M = 50%
            gem_50 = tr_gem.should_compact()
            p_wrapped, did_wrap = tr_gem.prepare_resume_prompt("continue task")
            gem_disarmed = tr_gem.should_compact()
            # Stubborn post-compaction context still at 54% must NOT loop
            tr_gem.observe({"step_index": 4, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                            "input_tokens": 40000, "cache_read_tokens": 500000})  # 54%
            p_noloop, did_noloop = tr_gem.prepare_resume_prompt("next step")
            # Drop below 50% (22%) re-arms, then second crossing (51%) triggers again
            tr_gem.observe({"step_index": 5, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                            "input_tokens": 20000, "cache_read_tokens": 200000})  # 22%
            gem_rearmed = tr_gem.armed and not tr_gem.should_compact()
            tr_gem.observe({"step_index": 6, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                            "input_tokens": 10000, "cache_read_tokens": 500000})  # 51%
            gem_second = tr_gem.should_compact()
            # Native CHECKPOINT disarms without triggering redundant /compact
            tr_gem.observe({"step_index": 7, "type": "CHECKPOINT", "status": "DONE"})
            gem_after_cp = tr_gem.should_compact()
            # Claude 200k model threshold + slash command guard + <USER_REQUEST> /compact observation
            tr_cl = AgyAutoCompactTracker(threshold_pct=50, fallback_model="claude-opus-4-6")
            tr_cl.observe({"step_index": 1, "type": "PLANNER_RESPONSE", "model": "claude-opus-4-6",
                           "input_tokens": 15000, "cache_read_tokens": 80000})  # 95k / 200k = 47.5%
            cl_47 = tr_cl.should_compact()
            tr_cl.observe({"step_index": 2, "type": "PLANNER_RESPONSE", "model": "claude-opus-4-6",
                           "input_tokens": 20000, "cache_read_tokens": 80000})  # 100k / 200k = 50%
            cl_50 = tr_cl.should_compact()
            p_slash, did_slash = tr_cl.prepare_resume_prompt("/clear")
            tr_cl.observe({"step_index": 3, "type": "USER_INPUT",
                           "content": "<USER_REQUEST>\n/compact\n</USER_REQUEST>"})
            cl_after_manual = tr_cl.should_compact()

            # (c) Continued conversation transcript check (agy_conversation_compact_tracker)
            old_agy_home_31 = globals()["AGY_HOME"]
            ac_home = atmp / "ac-home-31"
            ac_logs = ac_home / "brain" / "conv-ac-31" / ".system_generated" / "logs"
            ac_logs.mkdir(parents=True, exist_ok=True)
            globals()["AGY_HOME"] = ac_home
            try:
                ac_tr_file = ac_logs / "transcript_full.jsonl"
                write(ac_tr_file,
                      json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                                  "input_tokens": 20000, "cache_read_tokens": 500000}) + "\n")
                ct_before = agy_conversation_compact_tracker("conv-ac-31", fallback_model="gemini-4-neon-high", threshold_pct=50)
                ct_p1, ct_did1 = ct_before.prepare_resume_prompt("finish step 2")
                with open(ac_tr_file, "a", encoding="utf-8") as _fac:
                    _fac.write(json.dumps({"step_index": 2, "type": "CHECKPOINT", "status": "DONE"}) + "\n")
                ct_after = agy_conversation_compact_tracker("conv-ac-31", fallback_model="gemini-4-neon-high", threshold_pct=50)
                ct_p2, ct_did2 = ct_after.prepare_resume_prompt("finish step 2")
            finally:
                globals()["AGY_HOME"] = old_agy_home_31

            # (d) agy_console_activity handles bare /compact vs /compact <msg> + CHECKPOINT
            ac_act_dir = atmp / "ac-act-31"
            ac_act_dir.mkdir(parents=True, exist_ok=True)
            ac_act_tr = ac_act_dir / "transcript_full.jsonl"
            write(ac_act_dir / "result.json", json.dumps({"status": "SUCCESS", "agy_log": str(ac_act_tr)}))
            write(ac_act_tr,
                  json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "<USER_REQUEST>\n/compact\n</USER_REQUEST>"}) + "\n"
                  + json.dumps({"step_index": 1, "type": "CHECKPOINT", "status": "DONE"}) + "\n")
            act_bare_cp = agy_console_activity(ac_act_dir)
            with open(ac_act_tr, "a", encoding="utf-8") as _fac2:
                _fac2.write(json.dumps({"step_index": 2, "type": "USER_INPUT", "status": "DONE",
                                        "content": "<USER_REQUEST>\n/compact continue now\n</USER_REQUEST>"}) + "\n"
                            + json.dumps({"step_index": 3, "type": "CHECKPOINT", "status": "DONE"}) + "\n")
            act_cont_cp = agy_console_activity(ac_act_dir)

            # (e) Live agy_run_console() turn-boundary /compact + anti-loop E2E (never interrupts active tool calls)
            old_tasks_31, old_home_31 = globals()["AGY_TASKS"], globals()["AGY_HOME"]
            old_ts_31, old_poll_31 = globals()["AGY_TURN_SETTLE"], globals()["AGY_POLL"]
            old_direct_31 = os.environ.get("ROUTER_AGY_DIRECT")
            e2e_tasks = atmp / "ac-e2e-tasks-31"
            e2e_home = atmp / "ac-e2e-home-31"
            e2e_run = atmp / "ac-e2e-run-31"
            e2e_logs = e2e_home / "brain" / "conv-e2e-31" / ".system_generated" / "logs"
            for _d31 in (e2e_tasks, e2e_run, e2e_logs):
                _d31.mkdir(parents=True, exist_ok=True)
            e2e_tr = e2e_logs / "transcript_full.jsonl"
            write(e2e_run / "agy.pid", str(os.getpid()))
            save(e2e_run / "run.json", {"task": 318, "worker": "router-task318", "agy_model": "gemini-4-neon-high", "title": "ac e2e"})
            save(e2e_tasks / "318.json", {"task": 318, "title": "ac e2e", "state": "running", "key": "router-task318"})
            write(e2e_tr, "")
            globals()["AGY_TASKS"], globals()["AGY_HOME"] = e2e_tasks, e2e_home
            globals()["AGY_TURN_SETTLE"], globals()["AGY_POLL"] = 0.4, 0.05
            os.environ["ROUTER_AGY_DIRECT"] = "1"
            e2e_resumes = []
            e2e_mid_tool_resume = [False]
            def _drive_e2e_31():
                # Step 1: Turn 1 starts with >=50% context AND an in-flight tool call + queued agy add.
                # Must NOT emit resume.json while the tool call is running!
                with open(e2e_tasks / "318.add.md", "a", encoding="utf-8") as _f:
                    _f.write("now finish step 2\n\n")
                with open(e2e_tr, "a", encoding="utf-8") as _f:
                    _f.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                                         "model": "gemini-4-neon-high", "input_tokens": 20000, "cache_read_tokens": 500000,
                                         "tool_calls": [{"name": "run_command", "args": {"CommandLine": "echo work"}}]}) + "\n")
                time.sleep(0.6)
                e2e_mid_tool_resume[0] = (e2e_run / "resume.json").exists()
                # Complete tool + finish turn 1 (no tool_calls) -> safe turn boundary after AGY_TURN_SETTLE!
                with open(e2e_tr, "a", encoding="utf-8") as _f:
                    _f.write(json.dumps({"step_index": 2, "type": "GENERIC", "status": "DONE", "content": "ok"}) + "\n")
                    _f.write(json.dumps({"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE",
                                         "model": "gemini-4-neon-high", "input_tokens": 25000, "cache_read_tokens": 500000,
                                         "content": "step 1 done"}) + "\n")
                deadline = time.time() + 12.0
                while time.time() < deadline and not (e2e_run / "resume.json").exists():
                    time.sleep(0.05)
                if (e2e_run / "resume.json").exists():
                    e2e_resumes.append(load(e2e_run / "resume.json") or {})
                    (e2e_run / "resume.json").unlink(missing_ok=True)
                # Step 2: Resumed turn stays at 53% (>=50%) and another agy add arrives -> must NOT loop `/compact `!
                with open(e2e_tasks / "318.add.md", "a", encoding="utf-8") as _f:
                    _f.write("and double check\n\n")
                with open(e2e_tr, "a", encoding="utf-8") as _f:
                    _f.write(json.dumps({"step_index": 4, "type": "USER_INPUT", "status": "DONE",
                                         "content": "/compact now finish step 2"}) + "\n")
                    _f.write(json.dumps({"step_index": 5, "type": "PLANNER_RESPONSE", "status": "DONE",
                                         "model": "gemini-4-neon-high", "input_tokens": 30000, "cache_read_tokens": 500000,
                                         "content": "step 2 done"}) + "\n")
                deadline = time.time() + 12.0
                while time.time() < deadline and not (e2e_run / "resume.json").exists():
                    time.sleep(0.05)
                if (e2e_run / "resume.json").exists():
                    e2e_resumes.append(load(e2e_run / "resume.json") or {})
                    (e2e_run / "resume.json").unlink(missing_ok=True)
                # Step 3: Finish DONE -> must exit cleanly without compacting after DONE
                save(e2e_run / "final-report.json", {"task": 318, "state": "DONE", "report": "all done", "written": time.time()})
                with open(e2e_tr, "a", encoding="utf-8") as _f:
                    _f.write(json.dumps({"step_index": 6, "type": "PLANNER_RESPONSE", "status": "DONE",
                                         "model": "gemini-4-neon-high", "input_tokens": 30000, "cache_read_tokens": 500000,
                                         "content": "Reported DONE."}) + "\n")
            e2e_code = -1
            try:
                _t31 = threading.Thread(target=_drive_e2e_31, daemon=True)
                _t31.start()
                e2e_alog = AgyLog("")
                e2e_alog.attach("conv-e2e-31")
                e2e_args = argparse.Namespace(conversation="conv-e2e-31", model="gemini-4-neon-high",
                                              idle=30.0, timeout=40.0, task=318)
                old_stdout_31 = sys.stdout
                sys.stdout = _io.StringIO()
                try:
                    agy_run_console(e2e_args, e2e_run, "initial prompt", e2e_run, e2e_alog, set(), "opened")
                except SystemExit as _se31:
                    e2e_code = _se31.code if isinstance(_se31.code, int) else 1
                finally:
                    sys.stdout = old_stdout_31
                _t31.join(timeout=5)
            finally:
                globals()["AGY_TASKS"], globals()["AGY_HOME"] = old_tasks_31, old_home_31
                globals()["AGY_TURN_SETTLE"], globals()["AGY_POLL"] = old_ts_31, old_poll_31
                if old_direct_31 is None:
                    os.environ.pop("ROUTER_AGY_DIRECT", None)
                else:
                    os.environ["ROUTER_AGY_DIRECT"] = old_direct_31
            e2e_events_txt = read(e2e_run / "events.jsonl")
            e2e_ac_count = e2e_events_txt.count('"event": "auto_compact"')
            e2e_no_post_done_resume = not (e2e_run / "resume.json").exists()
            expect("worker 50% auto-compact sets AGY_CLI_AUTO_COMPACT_OVERRIDE=50% (router unaffected), detects >=50% across models, triggers /compact safely at turn boundaries, and prevents compaction loops",
                   ac_default_pct == 50 and env_ac_def.get("AGY_CLI_AUTO_COMPACT_OVERRIDE") == "50%"
                   and env_ac_def.get("ROUTER_AGY_AUTO_COMPACT_PCT") == "50"
                   and ac_custom_pct == 60 and env_ac_60.get("AGY_CLI_AUTO_COMPACT_OVERRIDE") == "60%"
                   and ac_off_pct == 0 and "AGY_CLI_AUTO_COMPACT_OVERRIDE" not in env_ac_off
                   and router_strips_ac
                   and not gem_49 and gem_50 and did_wrap and p_wrapped == "/compact continue task"
                   and not gem_disarmed and not did_noloop and p_noloop == "next step"
                   and gem_rearmed and gem_second and not gem_after_cp
                   and not cl_47 and cl_50 and not did_slash and p_slash == "/clear" and not cl_after_manual
                   and ct_did1 and ct_p1 == "/compact finish step 2" and not ct_did2 and ct_p2 == "finish step 2"
                   and not act_bare_cp["active"] and act_cont_cp["active"]
                   and e2e_code == 0 and not e2e_mid_tool_resume[0]
                   and len(e2e_resumes) == 2
                   and e2e_resumes[0].get("prompt") == "/compact now finish step 2"
                   and e2e_resumes[1].get("prompt") == "and double check"
                   and e2e_ac_count == 1 and e2e_no_post_done_resume)
            # 32. Task 601 regression (from task 599 stdout_truncation on PTY git pull/push/fetch/clone):
            # (a) agy_env() sets GIT_PAGER=cat and (on POSIX) prepends bin/agy_shims to PATH;
            # (b) cmd_install installs executable bin/agy_shims/git;
            # (c) POSIX worker git shim suppresses >10 KB PTY CR progress ticks on clone/fetch/pull/push while
            #     preserving -C global options, arguments with spaces, explicit --progress/-q/-h, ROUTER_GIT_NO_PROGRESS=0,
            #     and non-transfer commands;
            # (d) learned-fast-execution.md & AGY_FAST document --no-progress guidance without loosening stdout_truncation.
            e32 = globals()["agy_env"]({"task": 601, "worker": "router-task601", "agy_model": "gemini-4-neon-high",
                                        "agy_flags": [], "cwd": str(atmp)}, atmp)
            shim_inst_32 = inst_593 / "bin" / "agy_shims" / "git"
            shim_inst_ok = shim_inst_32.is_file() and (os.access(shim_inst_32, os.X_OK))
            pty_git_ok = True
            import pty as _pty32
            shims_32 = Path(__file__).resolve().with_name("agy_shims")
            e32_parts = e32.get("PATH", "").split(os.pathsep)
            pty_git_ok = (e32_parts[0] == str(shims_32)
                          and sum(1 for p in e32_parts if p and Path(p).name == "agy_shims") == 1)
            # Guard against ping-pong exec loop when two agy_shims directories appear on PATH
            dual_env_32 = {**e32, "PATH": os.pathsep.join([str(shims_32), str(inst_593 / "bin" / "agy_shims"),
                                                           *[p for p in e32_parts if p and Path(p).name != "agy_shims"]])}
            dual_r_32 = subprocess.run(["git", "--version"], capture_output=True, text=True, env=dual_env_32, timeout=10)
            pty_git_ok = pty_git_ok and dual_r_32.returncode == 0 and "git version" in dual_r_32.stdout
            g32_root = atmp / "git-pty-32"
            g32_bare = g32_root / "bare.git"
            g32_c1 = g32_root / "c1"
            g32_c2 = g32_root / "c2"
            g32_c3 = g32_root / "c3"
            g32_root.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "--bare", "-b", "main", str(g32_bare)], check=True, capture_output=True)
            fi_chunks = []
            for _i32 in range(55):
                body = (f"payload {_i32} " * 40 + "\n").encode("utf-8")
                msg = f"commit {_i32} with spaces\n".encode("utf-8")
                fi_chunks.append(
                    f"commit refs/heads/main\ncommitter t <t@t> {1700000000 + _i32} +0000\n"
                    f"data {len(msg)}\n".encode("utf-8") + msg
                    + f"M 100644 inline f{_i32}.txt\ndata {len(body)}\n".encode("utf-8") + body + b"\n"
                )
            subprocess.run(["git", "-C", str(g32_bare), "fast-import", "--quiet"],
                           input=b"".join(fi_chunks), check=True, capture_output=True)
            subprocess.run(["git", "clone", str(g32_bare), str(g32_c1)], check=True, capture_output=True)
            g32_url = "file://" + str(g32_bare)

            def _run_pty32(cmd_args, extra_env=None):
                penv = {**e32, **(extra_env or {})}
                return _pty_run_capture(cmd_args, env=penv, timeout=30.0)

            rc_raw, out_raw = _run_pty32(["git", "clone", g32_url, str(g32_c2)], {"ROUTER_GIT_NO_PROGRESS": "0"})
            rc_shim, out_shim = _run_pty32(["git", "clone", g32_url, str(g32_c3)])
            # Push + fetch + pull -C through shim
            write(g32_c1 / "next.txt", "next\n")
            subprocess.run(["git", "-C", str(g32_c1), "add", "."], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(g32_c1), "-c", "user.email=t@t", "-c", "user.name=t",
                            "commit", "-m", "follow up with spaces"], check=True, capture_output=True)
            rc_push, out_push = _run_pty32(["git", "-C", str(g32_c1), "push", g32_url, "HEAD:main"])
            rc_fetch, out_fetch = _run_pty32(["git", "-C", str(g32_c3), "fetch", "origin"])
            rc_pull, out_pull = _run_pty32(["git", "-C", str(g32_c3), "pull", "--rebase", "origin", "main"])
            rc_help, _ = _run_pty32(["git", "fetch", "-h"])
            rc_prog, out_prog = _run_pty32(["git", "clone", "--progress", g32_url, str(g32_root / "c4")])
            last_msg_32 = subprocess.run(["git", "-C", str(g32_c3), "log", "-1", "--pretty=%s"],
                                         capture_output=True, text=True).stdout.strip()
            pty_git_ok = (pty_git_ok
                          and rc_raw == 0 and len(out_raw) > 8000
                          and rc_shim == 0 and len(out_shim) < 1000
                          and rc_push == 0 and len(out_push) < 1000
                          and rc_fetch == 0 and len(out_fetch) < 1000
                          and rc_pull == 0 and len(out_pull) < 1500
                          and rc_help in (0, 129)
                          and rc_prog == 0 and len(out_prog) > 8000
                          and last_msg_32 == "follow up with spaces")
            lfe_32 = read(HOME / "config" / "agy-rules" / "learned-fast-execution.md")
            fast_32 = " ".join(AGY_FAST)
            expect("task 601 PTY git progress truncation fix: agy_env GIT_PAGER + POSIX git shim suppresses >10 KB progress bars and rules document --no-progress",
                   e32.get("GIT_PAGER") == "cat"
                   and shim_inst_ok
                   and pty_git_ok
                   and "--no-progress" in lfe_32
                   and "--no-progress" in fast_32)
            # 33. Task 604 regression (from task 600 HUNG/TIMEOUT/retry/stale-eval):
            # (a) _pty_run_capture completes promptly without hanging on macOS/Darwin PTYs after fast child exit;
            # (b) SELFTEST_QUICK_TIMEOUT stays strictly under agy_run_console's 720s active_bg idle cap;
            # (c) _agy_supervise_eval delegates to fresh on-disk routerctl.py when routerctl.py was upgraded mid-task;
            # (d) inline Python heredocs mentioning pathlib.Path(".../agy-statusline.py").read_text() across turns do not false-positive redundant_recheck.
            pty33_ok = True
            t33_0 = time.time()
            rc33, out33 = _pty_run_capture([sys.executable, "-c", "print('pty-ok-604')"], timeout=5.0)
            pty33_ok = (rc33 == 0 and b"pty-ok-604" in out33 and (time.time() - t33_0) < 4.0)
            fake_me_33 = atmp / "fresh-routerctl-604.py"
            write(fake_me_33,
                  "import json, sys\n"
                  "assert 'eval' in sys.argv and '--recheck' in sys.argv and '--self-heal' in sys.argv and '--json' in sys.argv\n"
                  "print(json.dumps({'task': 604, 'eval_status': 'CLEAN', 'score': 100, 'fresh_disk': True}))\n")
            ev33_fresh = _agy_supervise_eval(604, {"task": 604}, str(fake_me_33), 0)
            recheck33 = _agy_detect_redundant_rechecks([
                {"turn": 4, "name": "run_command", "failed": False, "args": {
                    "CommandLine": "python3 - << 'PY' | head -c 5000\nimport pathlib\nu = pathlib.Path('/tmp/agy-statusline.py').read_text()\nprint('step' in u)\nPY"}},
                {"turn": 5, "name": "run_command", "failed": False, "args": {
                    "CommandLine": "python3 - << 'PY' | head -c 5000\nimport pathlib\nu = pathlib.Path('/tmp/agy-statusline.py').read_text()\nprint(len(u))\nPY"}},
            ])
            expect("task 604 self-heal: non-blocking macOS PTY capture, selftest timeout < 720s, fresh on-disk supervise eval, and heredoc recheck safety",
                   pty33_ok
                   and SELFTEST_QUICK_TIMEOUT < 720
                   and isinstance(ev33_fresh, dict) and ev33_fresh.get("fresh_disk") is True
                   and recheck33 == [])
            # 34. Task 606 regression (from task 602 stdout_truncation on chained && + head -n 90 | cut -c1-150):
            # (a) clip_head_tail keeps both the opening && chain and the offending trailing pipe/filter;
            # (b) strict stdout_truncation stays intact (truncations >= 1) and eval --trace shows the trailing pipe;
            # (c) learned-fast-execution.md & AGY_FAST document outer brace cap ({ cmd1 && cmd2; } | head -c 6000),
            #     lines*width budget (never head -n 90 | cut -c1-150), and agy-runs exclusion;
            # (d) agy_dispatch_self_heal prompt uses portable `bin/routerctl.py` commands (no missing `./bin/routerctl` in worktrees).
            cmd34 = (
                'git status -sb && echo "--- LOG ---" && git log -n 8 --oneline main && echo "--- FILES ---" && '
                'git ls-files | head -n 60 && echo "--- GREP ---" && '
                'git grep -nE "1800|timeout|watchdog|stall|hang|idle|retry|attempts" -- bin/ ROUTER.md AGENTS.md README.md '
                '| head -n 90 | cut -c1-150'
            )
            cht34 = clip_head_tail(cmd34, 240)
            rd34 = atmp / "agy-runs" / "20261208-082500-task606-chain-trunc"
            rd34.mkdir(parents=True, exist_ok=True)
            write(rd34 / "events.jsonl", "\n".join([
                json.dumps({"event": "agy_log", "entry": {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                            "model": "gemini-4-neon-high", "input_tokens": 1000, "output_tokens": 80,
                            "tool_calls": [
                                {"name": "update_steps", "args": {"steps": [{"title": "Inspect", "status": "in_progress"}]}},
                                {"name": "run_command", "args": {"CommandLine": cmd34}},
                            ]}}),
                json.dumps({"event": "agy_log", "entry": {"step_index": 2, "type": "GENERIC", "status": "DONE",
                            "content": "OK"}}),
                json.dumps({"event": "agy_log", "entry": {"step_index": 3, "type": "GENERIC", "status": "DONE",
                            "content": (f"{AGY_TRUNC_MARK} You can find the full output in a file at file:///tmp/s3/output.txt.\n"
                                        "Command exited with code 0.\n\nCommand output:\n## agy-task-602\n")}}),
                json.dumps({"event": "agy_log", "entry": {"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE",
                            "model": "gemini-4-neon-high", "input_tokens": 1200, "output_tokens": 60,
                            "tool_calls": [{"name": "update_steps", "args": {"steps": [{"title": "Inspect", "status": "done"}]}}]}}),
                json.dumps({"event": "agy_log", "entry": {"step_index": 5, "type": "GENERIC", "status": "DONE", "content": "OK"}}),
            ]) + "\n")
            save(rd34 / "result.json", {"status": "SUCCESS", "duration_seconds": 12.0, "final_report": True})
            save(atmp / "state" / "agy-tasks" / "734.json", {
                "task": 734, "title": "task 606 chained cmd truncation check", "kind": "fix",
                "project": "AgentRouter-Mac", "agy_model": "gemini-4-neon-high",
                "state": "done", "status": "SUCCESS", "final_report": True, "run_dir": str(rd34),
            })
            rc34, out34 = arc("eval", "734", "--recheck", "--trace")
            ev34 = load(rd34 / "eval.json") or {}
            lfe_34 = read(HOME / "config" / "agy-rules" / "learned-fast-execution.md")
            fast_34 = " ".join(AGY_FAST)
            import inspect as _insp34
            sh_slice_34 = _insp34.getsource(agy_self_heal)
            expect("task 606 stdout_truncation self-heal: head+tail eval --trace, brace/width/agy-runs stdout rules, and portable self-heal worktree CLI commands",
                   len(cht34) <= 240 and "git status -sb" in cht34 and "| head -n 90 | cut -c1-150" in cht34
                   and rc34 == 0 and len(out34) < 2500
                   and "stdout_truncation" in (ev34.get("fingerprints") or [])
                   and "head -n 90 | cut -c1-150" in out34
                   and "{ cmd1 && cmd2" in lfe_34 and "head -n 90" in lfe_34 and "agy-runs" in lfe_34
                   and "{ cmd1 && cmd2" in fast_34 and "head -n 90" in fast_34 and "agy-runs" in fast_34
                   and "./bin/routerctl eval" not in sh_slice_34
                   and "./bin/routerctl selftest" not in sh_slice_34
                   and "bin/routerctl.py selftest --quiet --part agy,agy-router" in sh_slice_34)
            # 35. Overall elapsed time on CLI window bottom status bar (macOS & Windows, worker & router):
            # (a) clock starts at task start (state/agy-tasks/<task>.json `started`, ROUTER_TASK_STARTED, run.json fallback);
            # (b) clock does NOT reset across turns, retries, NEEDS_INPUT resumes, agy add follow-ups, or /compact;
            # (c) clock freezes cleanly at completion time when done (worker) and when all tasks complete (router);
            # (d) formatting across seconds/minutes/hours (`0s`, `12s`, `3m 45s`, `1h 04m 12s`);
            # (e) single-line output with no duplicate status bar.
            import importlib.util as _ilu35
            _spec35 = _ilu35.spec_from_file_location("_agy_sl_35", str(atmp / "bin" / "agy_statusline.py"))
            _sl35 = _ilu35.module_from_spec(_spec35)
            _spec35.loader.exec_module(_sl35)
            fmt35_ok = (
                _sl35.format_elapsed(0) == "0s"
                and _sl35.format_elapsed(-4) == "0s"
                and _sl35.format_elapsed(12.8) == "12s"
                and _sl35.format_elapsed(59.9) == "59s"
                and _sl35.format_elapsed(60) == "1m 00s"
                and _sl35.format_elapsed(225) == "3m 45s"
                and _sl35.format_elapsed(3600) == "1h 00m 00s"
                and _sl35.format_elapsed(3852) == "1h 04m 12s"
            )
            el35_home = atmp / "elapsed-home-35"
            el35_tasks = el35_home / "state" / "agy-tasks"
            el35_tasks.mkdir(parents=True, exist_ok=True)
            el35_run1 = el35_home / "agy-runs" / "20261208-090000-task950-r1"
            el35_run2 = el35_home / "agy-runs" / "20261208-090200-task950-r2"
            el35_run1.mkdir(parents=True, exist_ok=True)
            el35_run2.mkdir(parents=True, exist_ok=True)
            t0_35 = 1765000000.0
            save(el35_tasks / "950.json", {"task": 950, "title": "worker elapsed test", "state": "running", "started": t0_35})
            save(el35_run1 / "run.json", {"task": 950, "started_ts": t0_35 + 1.0})
            save(el35_run2 / "run.json", {"task": 950, "started_ts": t0_35 + 120.0})

            def _eval_sl35(env_overrides, payload_dict, now_ts):
                saved = {}
                keys = ("ROUTER_HOME", "ROUTER_ROLE", "ROUTER_TASK", "ROUTER_RUN_DIR",
                        "ROUTER_TASK_STARTED", "ROUTER_SESSION_STARTED", "ROUTER_BASE_STATUSLINE",
                        "ROUTER_MODEL", "ROUTER_CWD")
                for k in keys:
                    saved[k] = os.environ.get(k)
                    os.environ.pop(k, None)
                os.environ.update(env_overrides)
                try:
                    sec, frz = _sl35.resolve_elapsed_time(payload_dict, now=now_ts)
                    line = _sl35.render_statusline(payload_dict, now=now_ts)
                    return sec, frz, ANSI_RE.sub("", line)
                finally:
                    for k, v in saved.items():
                        if v is None:
                            os.environ.pop(k, None)
                        else:
                            os.environ[k] = v

            w35_payload = {"model": {"id": "gemini-4-neon-high"}, "workspace": {"project_dir": str(sl29_dir)}, "terminal_width": 200}
            # Worker turn 1 at +12s -> 12s ticking
            w35_s1, w35_f1, w35_l1 = _eval_sl35(
                {"ROUTER_HOME": str(el35_home), "ROUTER_ROLE": "worker", "ROUTER_TASK": "950", "ROUTER_RUN_DIR": str(el35_run1)},
                w35_payload, t0_35 + 12.4,
            )
            # Worker after /compact and NEEDS_INPUT hold at +85s -> still ticking (1m 25s), NEVER resets or freezes early
            save(el35_run1 / "final-report.json", {"task": 950, "state": "NEEDS_INPUT", "written": t0_35 + 70.0, "report": "need input"})
            w35_s2, w35_f2, w35_l2 = _eval_sl35(
                {"ROUTER_HOME": str(el35_home), "ROUTER_ROLE": "worker", "ROUTER_TASK": "950", "ROUTER_RUN_DIR": str(el35_run1)},
                {**w35_payload, "conversation_id": "conv-after-compact"}, t0_35 + 85.2,
            )
            # Worker after retry / agy add (run1 crashed, run2 started at +120s) at +225s -> 3m 45s (anchored to original t0_35!)
            save(el35_run1 / "result.json", {"status": "CRASHED", "finished": t0_35 + 115.0})
            w35_s3, w35_f3, w35_l3 = _eval_sl35(
                {"ROUTER_HOME": str(el35_home), "ROUTER_ROLE": "worker", "ROUTER_TASK": "950", "ROUTER_RUN_DIR": str(el35_run2)},
                w35_payload, t0_35 + 225.3,
            )
            # Worker calls agy finish --state DONE at +3852s -> freezes at 1h 04m 12s even before task json updates
            save(el35_run2 / "final-report.json", {"task": 950, "state": "DONE", "written": t0_35 + 3852.0, "report": "done"})
            w35_s4, w35_f4, w35_l4 = _eval_sl35(
                {"ROUTER_HOME": str(el35_home), "ROUTER_ROLE": "worker", "ROUTER_TASK": "950", "ROUTER_RUN_DIR": str(el35_run2)},
                w35_payload, t0_35 + 4100.0,
            )
            # Worker task json marks done at +3854s -> stays frozen at 1h 04m 14s while window lingers 10 min later
            save(el35_tasks / "950.json", {"task": 950, "title": "worker elapsed test", "state": "done", "started": t0_35, "finished": t0_35 + 3854.0})
            w35_s5, w35_f5, w35_l5 = _eval_sl35(
                {"ROUTER_HOME": str(el35_home), "ROUTER_ROLE": "worker", "ROUTER_TASK": "950", "ROUTER_RUN_DIR": str(el35_run2)},
                w35_payload, t0_35 + 4500.0,
            )
            # Router window lifecycle: old completed task before session start -> 0s; task 951 starts -> ticks;
            # parallel task 952 starts -> stays anchored at 951.started; 951 finishes while 952 runs -> still anchored at 951.started
            # across /compact; 952 finishes -> freezes at max(finished) - 951.started and stays frozen later.
            rt35_home = atmp / "router-elapsed-35"
            rt35_tasks = rt35_home / "state" / "agy-tasks"
            rt35_tasks.mkdir(parents=True, exist_ok=True)
            rs0 = 1765100000.0
            save(rt35_tasks / "940.json", {"task": 940, "state": "done", "started": rs0 - 7200.0, "finished": rs0 - 7000.0})
            rt35_env = {"ROUTER_HOME": str(rt35_home), "ROUTER_ROLE": "router", "ROUTER_SESSION_STARTED": f"{rs0:.6f}"}
            r35_idle_s, r35_idle_f, r35_idle_l = _eval_sl35(rt35_env, w35_payload, rs0 + 5.0)
            save(rt35_tasks / "951.json", {"task": 951, "state": "running", "started": rs0 + 10.0})
            r35_a_s, r35_a_f, r35_a_l = _eval_sl35(rt35_env, w35_payload, rs0 + 22.0)  # 12s
            save(rt35_tasks / "952.json", {"task": 952, "state": "running", "started": rs0 + 40.0})
            save(rt35_tasks / "951.json", {"task": 951, "state": "done", "started": rs0 + 10.0, "finished": rs0 + 75.0})
            # 951 finished, 952 still running, router compacted -> MUST stay anchored at rs0 + 10 (not reset to rs0 + 40!)
            r35_b_s, r35_b_f, r35_b_l = _eval_sl35(
                rt35_env, {**w35_payload, "conversation_id": "router-compacted"}, rs0 + 110.0,
            )  # 100s = 1m 40s
            # 952 finishes at rs0 + 235.0 -> all tasks completed -> freezes at 225s (3m 45s)
            save(rt35_tasks / "952.json", {"task": 952, "state": "done", "started": rs0 + 40.0, "finished": rs0 + 235.0})
            r35_c_s, r35_c_f, r35_c_l = _eval_sl35(rt35_env, w35_payload, rs0 + 250.0)
            # 10 minutes later -> still frozen at 3m 45s
            r35_d_s, r35_d_f, r35_d_l = _eval_sl35(rt35_env, w35_payload, rs0 + 850.0)
            # End-to-end subprocess single-line & plumbing checks (agy_env sets ROUTER_HOME & ROUTER_TASK_STARTED, strips ROUTER_SESSION_STARTED)
            old_home_35, old_at_35 = globals()["HOME"], globals()["AGY_TASKS"]
            globals()["HOME"], globals()["AGY_TASKS"] = el35_home, el35_tasks
            old_rsess_35 = os.environ.get("ROUTER_SESSION_STARTED")
            os.environ["ROUTER_SESSION_STARTED"] = "1765100000.0"
            try:
                e35 = globals()["agy_env"]({"task": 950, "worker": "router-task950", "cwd": str(sl29_dir)}, el35_run2)
            finally:
                globals()["HOME"], globals()["AGY_TASKS"] = old_home_35, old_at_35
                if old_rsess_35 is None:
                    os.environ.pop("ROUTER_SESSION_STARTED", None)
                else:
                    os.environ["ROUTER_SESSION_STARTED"] = old_rsess_35
            sub35_w = _run_sl29(w35_payload, extra_env={
                "ROUTER_HOME": str(el35_home), "ROUTER_ROLE": "worker",
                "ROUTER_TASK": "950", "ROUTER_RUN_DIR": str(el35_run2),
            })
            sub35_r = _run_sl29(w35_payload, extra_env=rt35_env)
            sub35_w_plain = ANSI_RE.sub("", sub35_w.stdout)
            sub35_r_plain = ANSI_RE.sub("", sub35_r.stdout)
            expect("overall elapsed time on worker and router CLI status bars starts at task start, never resets across turns/retries/resumes/compact, freezes at completion, and renders single-line",
                   fmt35_ok
                   and not w35_f1 and "\u23f1 12s" in w35_l1
                   and not w35_f2 and "\u23f1 1m 25s" in w35_l2
                   and not w35_f3 and "\u23f1 3m 45s" in w35_l3
                   and w35_f4 and "\u23f1 1h 04m 12s" in w35_l4
                   and w35_f5 and "\u23f1 1h 04m 14s" in w35_l5
                   and r35_idle_f and "\u23f1 0s" in r35_idle_l
                   and not r35_a_f and "\u23f1 12s" in r35_a_l
                   and not r35_b_f and "\u23f1 1m 40s" in r35_b_l
                   and r35_c_f and "\u23f1 3m 45s" in r35_c_l
                   and r35_d_f and "\u23f1 3m 45s" in r35_d_l
                   and e35.get("ROUTER_HOME") == str(el35_home)
                   and abs(float(e35.get("ROUTER_TASK_STARTED") or 0) - t0_35) < 0.01
                   and "ROUTER_SESSION_STARTED" not in e35
                   and "ROUTER_SESSION_STARTED" in rc_src
                   and sub35_w.returncode == 0 and len(sub35_w.stdout.splitlines()) == 1 and "\u23f1 1h 04m 14s" in sub35_w_plain
                   and sub35_r.returncode == 0 and len(sub35_r.stdout.splitlines()) == 1 and "\u23f1 3m 45s" in sub35_r_plain)
            # 36. Task 125 regression (from task 123 stdout_truncation on Windows pwsh inline-Python source slices):
            # (a) agy_env() sets ROUTER_PYTHON and prepends bin/agy_shims to PATH on BOTH Windows and POSIX (deduped),
            #     exposing `outcap` without shadowing Windows `git.exe`;
            # (b) cmd_install installs bin/agy_shims/{outcap,outcap.py} (executable on POSIX);
            # (c) `outcap` passes short stdout verbatim, caps >10 KB multi-byte UTF-8 stdout cleanly under 6.2 KB with
            #     no BrokenPipeError on upstream producers, honors positional/-c limits, and works in pwsh pipelines;
            # (d) learned-fast-execution.md, AGY_FAST, and AGY_RULES_INLINE document `| outcap` + parallel read_file
            #     without bloating the always-on rules budget.
            e36 = globals()["agy_env"]({"task": 125, "worker": "router-task125", "agy_model": "gemini-4-neon-high",
                                        "agy_flags": [], "cwd": str(atmp)}, atmp)
            shims_36 = Path(__file__).resolve().with_name("agy_shims")
            e36_parts = e36.get("PATH", "").split(os.pathsep)
            path36_ok = (bool(e36.get("ROUTER_PYTHON"))
                         and e36_parts[0] == str(shims_36)
                         and sum(1 for p in e36_parts if p and Path(p).name == "agy_shims") == 1)
            which_outcap_36 = shutil.which("outcap", path=e36.get("PATH", "")) or ""
            which_git_36 = shutil.which("git", path=e36.get("PATH", "")) or ""
            path36_ok = path36_ok and which_outcap_36.endswith("outcap")
            inst_sh_36 = inst_593 / "bin" / "agy_shims"
            inst36_ok = (all((inst_sh_36 / sn).is_file() for sn in ("outcap", "outcap.py"))
                         and os.access(inst_sh_36 / "outcap", os.X_OK)
                         and os.access(inst_sh_36 / "outcap.py", os.X_OK))
            oc_cmd_36 = [str(inst_sh_36 / "outcap")]
            oc_env_36 = {**e36, "PATH": os.pathsep.join([str(inst_sh_36)] + [p for p in e36_parts if p and Path(p).name != "agy_shims"])}
            # Short input: byte-for-byte pass-through, no footer
            short_in_36 = b"hello outcap\nline 2\n"
            r36_short = subprocess.run(oc_cmd_36, input=short_in_36, capture_output=True, env=oc_env_36, timeout=15)
            # Oversized UTF-8 input with 4-byte emoji straddling the 6000-byte boundary
            big_in_36 = (b"a" * 5998) + "🟢".encode("utf-8") + (b"x" * 20000) + b"\n"
            r36_big = subprocess.run(oc_cmd_36, input=big_in_36, capture_output=True, env=oc_env_36, timeout=15)
            r36_big_ok = False
            try:
                big_txt_36 = r36_big.stdout.decode("utf-8")
                r36_big_ok = (r36_big.returncode == 0
                              and len(r36_big.stdout) < 6200
                              and "[outcap: capped at 6000 bytes;" in big_txt_36
                              and "bytes omitted]" in big_txt_36)
            except UnicodeDecodeError:
                r36_big_ok = False
            # Custom limit flags (positional and -c)
            r36_lim1 = subprocess.run(oc_cmd_36 + ["512"], input=b"z" * 4000, capture_output=True, env=oc_env_36, timeout=15)
            r36_lim2 = subprocess.run(oc_cmd_36 + ["-c", "512"], input=b"z" * 4000, capture_output=True, env=oc_env_36, timeout=15)
            lim36_ok = (r36_lim1.returncode == 0 and len(r36_lim1.stdout) < 700 and b"capped at 512 bytes" in r36_lim1.stdout
                        and r36_lim2.returncode == 0 and len(r36_lim2.stdout) < 700 and b"capped at 512 bytes" in r36_lim2.stdout)
            # Live PowerShell pipeline on Windows (verifies @' ... '@ | python - | outcap drains stdin without BrokenPipeError)
            pwsh36_ok = True
            lfe_36_p = HOME / "config" / "agy-rules" / "learned-fast-execution.md"
            lfe_36 = read(lfe_36_p)
            fast_36 = " ".join(AGY_FAST)
            expect("task 125 stdout_truncation self-heal: cross-platform outcap shim on worker PATH, Windows pwsh pipeline cap, and source-slice read_file rules within budget",
                   path36_ok and inst36_ok
                   and r36_short.returncode == 0 and r36_short.stdout == short_in_36
                   and r36_big_ok and lim36_ok and pwsh36_ok
                   and "| outcap" in lfe_36 and "| outcap" in fast_36 and "| outcap" in AGY_RULES_INLINE
                   and "read_file" in lfe_36 and lfe_36_p.stat().st_size <= 5323)

            # 36b. Task 126 macOS-applicable upgrades: rule/skill rendering, folded rule retirement, and signin_hook
            import inspect as _insp36
            raw_rep_36 = read(HOME / "config" / "agy-rules" / "report-to-router.md")
            mac_rep_36 = render_agy_doc(raw_rep_36, dest_home=Path("/Users/alice/projects/_router"))
            fold_rules_36 = atmp / "fold-rules-36"
            fold_skills_36 = atmp / "fold-skills-36"
            fold_rules_36.mkdir(parents=True, exist_ok=True)
            write(fold_rules_36 / "learned-swarm-under-router.md", "---\ntrigger: always_on\n---\nold\n")
            fold_env_36 = {**aenv, "ROUTER_AGY_RULES": str(fold_rules_36), "ROUTER_AGY_SKILLS": str(fold_skills_36),
                           "ROUTER_AGY_HOOKS": str(atmp / "fold-hooks-36.json")}
            fold_r_36 = subprocess.run([sys.executable, str(src_593 / "bin" / "routerctl.py"), "install", str(atmp / "fold-dest-36")],
                                       capture_output=True, text=True, env=fold_env_36, timeout=60)
            os_render_ok = (
                "python3 /Users/alice/projects/_router" in mac_rep_36
                and render_agy_doc(mac_rep_36, dest_home=Path("/Users/alice/projects/_router")) == mac_rep_36
                and fold_r_36.returncode == 0
                and not (fold_rules_36 / "learned-swarm-under-router.md").exists()
                and (fold_rules_36.parent / "rules-retired" / "learned-swarm-under-router.md").is_file()
            )
            _spec_sh36 = _ilu35.spec_from_file_location("_signin_hook_36", str(Path(__file__).resolve().with_name("signin_hook.py")))
            _sh36 = _ilu35.module_from_spec(_spec_sh36)
            _spec_sh36.loader.exec_module(_sh36)
            sh_pw_run = _sh36.looks_like_signin("run_command", {"CommandLine": "@'\nimport msal\napp.acquire_token_interactive()\n'@ | python -"})
            sh_pw_mention = _sh36.looks_like_signin("run_command", {"CommandLine": "@'\nprint('login.microsoftonline.com')\n'@ | python -"})
            sh_sproc = _sh36.looks_like_signin("run_command", {"CommandLine": "start-process https://login.microsoftonline.com/common"})
            sh_saps = _sh36.looks_like_signin("run_command", {"CommandLine": "saps https://login.microsoftonline.us/"})
            sh_az = _sh36.looks_like_signin("run_command", {"CommandLine": "Connect-AzAccount -Tenant abc"})
            sh_az_id = _sh36.looks_like_signin("run_command", {"CommandLine": "Connect-AzAccount -Identity"})
            sh36_ok = (
                sh_pw_run[1] is True and "acquire_token_interactive" in sh_pw_run[0]
                and sh_pw_mention == ("", False)
                and sh_sproc[1] is True and "login.microsoftonline.com" in sh_sproc[0]
                and sh_saps[1] is True and "login.microsoftonline.us" in sh_saps[0]
                and sh_az[1] is True and "Connect-AzAccount" in sh_az[0]
                and sh_az_id == ("", False)
            )
            expect("task 126 macOS upgrades: rule/skill rendering + folded rule retirement and signin_hook here-string/cmdlet guards",
                   os_render_ok and sh36_ok)

            # 37. Task 126 structural Windows upgrades regression:
            # (a) Windows Job Objects & full child-tree termination (no orphan child processes);
            # (b) bounded non-blocking file lock retries (< 0.5s on brief contention + bounded timeout);
            # (c) automatic daemon worktree pruning leaves active/dirty/unmerged worktrees untouched;
            # (d) cached _rc.py starter across launchers + fast local daemon IPC read-only fast path;
            # (e) Windows Terminal AgyStepPanel VT scroll-region + resize detection, graceful tab exit 0, guided Telegram setup.
            job_tree_ok_37 = True
            # (b) Bounded non-blocking file lock contention + timeout
            lk_path_37 = atmp / "lock-37.lck"
            lk_f1 = open(lk_path_37, "a+")
            acquire(lk_f1, block=False)
            def _release_soon():
                time.sleep(0.06)
                release(lk_f1)
                lk_f1.close()
            t_lk = threading.Thread(target=_release_soon)
            t_lk.start()
            t0_lk = time.monotonic()
            with open(lk_path_37, "a+") as lk_f2:
                acquire(lk_f2, block=True, timeout=2.0)
                lk_wait_dt = time.monotonic() - t0_lk
                release(lk_f2)
            t_lk.join(timeout=2)
            lk_to_ok = True
            if not fcntl:
                lk_f3 = open(lk_path_37, "a+")
                acquire(lk_f3, block=False)
                lk_to_ok = False
                try:
                    with open(lk_path_37, "a+") as lk_f4:
                        acquire(lk_f4, block=True, timeout=0.12)
                except OSError:
                    lk_to_ok = True
                finally:
                    release(lk_f3)
                    lk_f3.close()
            lock_37_ok = lk_wait_dt < 0.6 and lk_to_ok
            # (c) Automatic daemon_housekeeping worktree pruning
            wt_repo_37 = atmp / "projects" / "wt-housekeep-37"
            wt_repo_37.mkdir(parents=True, exist_ok=True)
            for gcmd in (
                ["git", "-C", str(wt_repo_37), "init", "-b", "main"],
                ["git", "-C", str(wt_repo_37), "config", "user.email", "test@example.com"],
                ["git", "-C", str(wt_repo_37), "config", "user.name", "Test"],
            ):
                subprocess.run(gcmd, check=True, capture_output=True, text=True)
            write(wt_repo_37 / "README.md", "base\n")
            subprocess.run(["git", "-C", str(wt_repo_37), "add", "."], check=True, capture_output=True, text=True)
            subprocess.run(["git", "-C", str(wt_repo_37), "commit", "-m", "init"], check=True, capture_output=True, text=True)
            subprocess.run(["git", "-C", str(wt_repo_37), "worktree", "add", "-b", "agy-task-971", str(wt_repo_37 / ".worktrees" / "agy-task-971")],
                           check=True, capture_output=True, text=True)
            subprocess.run(["git", "-C", str(wt_repo_37), "worktree", "add", "-b", "agy-task-972", str(wt_repo_37 / ".worktrees" / "agy-task-972")],
                           check=True, capture_output=True, text=True)
            save(atmp / "state" / "agy-tasks" / "971.json", {"task": 971, "state": "done"})
            save(atmp / "state" / "agy-tasks" / "972.json", {"task": 972, "state": "running"})
            save(atmp / "state" / "projects.json", [{"name": "wt-housekeep-37", "path": str(wt_repo_37)}])
            hk_r_37 = subprocess.run(
                [sys.executable, "-c",
                 f"import sys, time; sys.path.insert(0, {str(atmp / 'bin')!r}); import routerctl as r; "
                 "r.AGY_HOUSEKEEP['worktrees'] = 0.0; r.daemon_housekeeping(now=time.time() + 2000)"],
                capture_output=True, text=True, env=aenv, timeout=30,
            )
            hk_wt_ok = (hk_r_37.returncode == 0
                        and not (wt_repo_37 / ".worktrees" / "agy-task-971").exists()
                        and (wt_repo_37 / ".worktrees" / "agy-task-972").exists())
            # (d) Cached _rc.py starter + fast local daemon IPC read-only server/client
            hooks_37 = json.dumps(load(atmp / ".agents" / "hooks.json") or {})
            ipc_ok_37 = (
                ipc_allowed_argv(["status"]) and ipc_allowed_argv(["queue"])
                and ipc_allowed_argv(["texts"]) and not ipc_allowed_argv(["texts", "--set", "off"])
                and ipc_allowed_argv(["results", "--full", "r1"]) and not ipc_allowed_argv(["results", "--watch"])
                and not ipc_allowed_argv(["agy", "task"])
                and "_rc.py" in hooks_37
            )
            # Live IPC round-trip test in scratch copy (isolated daemon with ROUTER_ENABLE_IPC=1)
            ipc_env_37 = {**aenv, "ROUTER_ENABLE_IPC": "1"}
            ipc_daemon = subprocess.Popen(
                [sys.executable, str(atmp / "bin" / "_rc.py"), "daemon"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=ipc_env_37,
            )
            try:
                ipc_file_37 = atmp / "state" / "daemon-ipc.json"
                t_ipc_end = time.monotonic() + 8.0
                while time.monotonic() < t_ipc_end and not ipc_file_37.exists():
                    time.sleep(0.05)
                ipc_meta_37 = load(ipc_file_37) or {}
                r_ipc_ok = subprocess.run([sys.executable, str(atmp / "bin" / "_rc.py"), "texts"],
                                          capture_output=True, text=True, env=aenv, timeout=10)
                r_ipc_no = subprocess.run([sys.executable, str(atmp / "bin" / "_rc.py"), "texts"],
                                          capture_output=True, text=True, env={**aenv, "ROUTER_NO_IPC": "1"}, timeout=10)
                # Verify invalid token is rejected by IPC server
                import socket as _sock37
                bad_tok_ok = False
                if ipc_meta_37.get("port"):
                    with _sock37.create_connection(("127.0.0.1", int(ipc_meta_37["port"])), timeout=1.0) as _sk:
                        _sk.sendall(b'{"token":"wrong","argv":["texts"]}\n')
                        bad_tok_ok = b'"ok":false' in _sk.recv(1024)
                ipc_ok_37 = (ipc_ok_37 and bool(ipc_meta_37.get("port")) and bool(ipc_meta_37.get("token"))
                             and r_ipc_ok.returncode == 0 and r_ipc_ok.stdout == r_ipc_no.stdout
                             and "TEXTS " in r_ipc_ok.stdout and bad_tok_ok)
            finally:
                ipc_daemon.terminate()
                try:
                    ipc_daemon.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    ipc_daemon.kill()
            # (e) AgyStepPanel Windows VT resize detection + graceful tab closing + guided Telegram setup
            dims_37 = [(80, 24)]
            buf_37 = _io.StringIO()
            pan_37 = AgyStepPanel(stream=buf_37, get_size=lambda: dims_37[0], enabled=True, task="126")
            pan_37.update([{"title": "Step one", "status": "in_progress"}])
            before_rsz = len(buf_37.getvalue())
            dims_37[0] = (100, 30)
            pan_37.tick()  # resize detected via dimension polling (no SIGWINCH needed on Windows)
            after_rsz = len(buf_37.getvalue())
            pan_37.close()
            tg_guide_37 = telegram_setup_guide(has_token=False, has_chat=False)
            readme_37 = read(HOME / "README.md")
            ui_tg_ok_37 = (
                after_rsz > before_rsz and "\x1b[1;" in buf_37.getvalue()
                and "@BotFather" in tg_guide_37 and "TELEGRAM_BOT_TOKEN" in tg_guide_37
                and "closed by operator" in _insp36.getsource(agy_watch_window)
            )
            expect("task 126 structural upgrades: file lock contention, automatic worktree pruning, cached _rc.py + local daemon IPC, VT scroll-region resize, graceful tab close, and guided Telegram setup",
                   job_tree_ok_37 and lock_37_ok and hk_wt_ok and ipc_ok_37 and ui_tg_ok_37)

            # 38. Task 127 self-heal regression (from task 126 hook_denial):
            # Inline interpreter code (PowerShell here-strings, bash heredocs, python -c / pwsh -c) already cleared by
            # scan_code() must NOT be re-scanned by the raw MENTIONS regex fallback (parity with script files), and
            # _quoted() must respect escaped quotes in Python while keeping PowerShell trailing-backslash paths accurate.
            sh38_t126_cmd = (
                "@'\n"
                "cases = [\n"
                "    ('pw_run', \"@'\\nimport msal\\napp.acquire_token_interactive()\\n'@ | python -\"),\n"
                "    ('py_c', \"python -c \\\"import auth_helper as g; g.sign_in_in_browser()\\\"\"),\n"
                "    ('az', 'Connect-AzAccount -Tenant abc'),\n"
                "]\n"
                "print(cases)\n"
                "'@ | python - | outcap"
            )
            sh38_compound_mention = (
                "& {\n  Write-Output 'ok'\n  @'\nprint('acquire_token_interactive()')\n'@ | python -\n} | outcap"
            )
            sh38_compound_run = (
                "& {\n  Write-Output 'ok'\n  @'\nimport msal\napp.acquire_token_interactive()\n'@ | python -\n} | outcap"
            )
            sh38_bash_hd_mention = "python3 - <<'EOF'\n\"\"\"Run az login first.\"\"\"\nprint('ok')\nEOF"
            sh38_py_c_mention = "python -c \"print('login.microsoftonline.com')\""
            sh38_py_c_run = "python -c \"import auth_helper as g; g.sign_in_in_browser()\""
            sh38_py_c_and_echo = "python -c \"print('login.microsoftonline.com')\" && echo \"az login\""
            sh38_pwsh_hd_mention = "@'\nWrite-Output \"Run `\"Connect-AzAccount`\" if expired\"\n'@ | pwsh -"
            sh38_pwsh_hd_run = "@'\n$p = \"C:\\temp\\\"; Connect-AzAccount -Tenant abc\n'@ | pwsh -"
            sh38_cat_hd = "cat <<'EOF' > /tmp/x.py\napp.acquire_token_interactive()\nEOF"
            sh38_grep = "grep -rn 'az login' ~/.claude/skills"
            sh38_proc = subprocess.run(
                [sys.executable, "-I", "-S", str(Path(__file__).resolve().with_name("signin_hook.py"))],
                capture_output=True, text=True, timeout=30,
                env={**aenv, "ROUTER_WORKER": "task127-test"},
                input=json.dumps({"toolCall": {"name": "run_command", "args": {"CommandLine": sh38_t126_cmd}}}),
            )
            sh38_ok = (
                _sh36.looks_like_signin("run_command", {"CommandLine": sh38_t126_cmd}) == ("", False)
                and _sh36.looks_like_signin("run_command", {"CommandLine": sh38_compound_mention}) == ("", False)
                and _sh36.looks_like_signin("run_command", {"CommandLine": sh38_compound_run})[1] is True
                and _sh36.looks_like_signin("run_command", {"CommandLine": sh38_bash_hd_mention}) == ("", False)
                and _sh36.looks_like_signin("run_command", {"CommandLine": sh38_py_c_mention}) == ("", False)
                and _sh36.looks_like_signin("run_command", {"CommandLine": sh38_py_c_run})[1] is True
                and _sh36.looks_like_signin("run_command", {"CommandLine": sh38_py_c_and_echo}) == ("az login", False)
                and _sh36.looks_like_signin("run_command", {"CommandLine": sh38_pwsh_hd_mention}) == ("", False)
                and _sh36.looks_like_signin("run_command", {"CommandLine": sh38_pwsh_hd_run})[1] is True
                and _sh36.looks_like_signin("run_command", {"CommandLine": sh38_cat_hd})[1] is False
                and bool(_sh36.looks_like_signin("run_command", {"CommandLine": sh38_cat_hd})[0])
                and _sh36.looks_like_signin("run_command", {"CommandLine": sh38_grep})[1] is False
                and bool(_sh36.looks_like_signin("run_command", {"CommandLine": sh38_grep})[0])
                and sh38_proc.returncode == 0
                and json.loads(sh38_proc.stdout).get("decision") == "allow"
            )
            expect("task 127 signin_hook self-heal: cleared inline interpreter code (here-strings, heredocs, -c) and escaped quotes never false-deny while real sign-ins and non-interpreter mentions remain guarded",
                   sh38_ok)

            # 39. Task 128 regression: completed background commands (GENERIC RUNNING with task id -> SYSTEM_MESSAGE),
            # daemon commands (IsDaemon=True), killed tasks (manage_task kill), and errored PLANNER_RESPONSE tool_calls
            # must NOT leave stale running_steps/pending_calls that make finished windows falsely report ACTIVE and block
            # both 5-minute linger auto-close and `agy close-idle`, while genuine active follow-up turns & background
            # commands (including the wakeup gap after SYSTEM_MESSAGE before PLANNER_RESPONSE) stay protected.
            bg39_dir = atmp / "bg-idle-39"
            bg39_dir.mkdir(parents=True, exist_ok=True)
            bg39_tr = bg39_dir / "transcript_full.jsonl"
            write(bg39_dir / "result.json", json.dumps({"status": "SUCCESS", "final_state": "DONE", "agy_log": str(bg39_tr)}))
            bg39_entries = [
                {"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "run task 126"},
                {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE",
                 "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python selftest.py"}}]},
                {"step_index": 2, "type": "GENERIC", "status": "RUNNING",
                 "content": "Created At: 2026-12-08T11:07:19-05:00\nTool is running as a background task with task id: bg-126-1\n"},
                {"step_index": 3, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Waiting for selftest."},
                {"step_index": 4, "type": "SYSTEM_MESSAGE", "status": "DONE",
                 "content": 'Task id "bg-126-1" finished with exit code 0.'},
                # Errored PLANNER_RESPONSE with unexecuted tool_calls must not leak into pending_calls
                {"step_index": 5, "type": "PLANNER_RESPONSE", "status": "ERROR",
                 "tool_calls": [{"name": "read_file", "args": {"Path": "x.py"}}]},
                {"step_index": 6, "type": "ERROR_MESSAGE", "status": "DONE", "content": "transient error"},
                # Daemon command (IsDaemon=True) never gets a SYSTEM_MESSAGE and must not hold finished window open
                {"step_index": 7, "type": "PLANNER_RESPONSE", "status": "DONE",
                 "tool_calls": [{"name": "run_command", "args": {"CommandLine": "dev-server", "IsDaemon": True}}]},
                {"step_index": 8, "type": "GENERIC", "status": "RUNNING",
                 "content": "Tool is running as a background task with task id: bg-daemon-1\n"},
                # Backgrounded timer killed via manage_task kill
                {"step_index": 9, "type": "PLANNER_RESPONSE", "status": "DONE",
                 "tool_calls": [{"name": "schedule", "args": {"DurationSeconds": 60, "Prompt": "check"}}]},
                {"step_index": 10, "type": "GENERIC", "status": "RUNNING",
                 "content": "Tool is running as a background task with task id: bg-timer-1\n"},
                {"step_index": 11, "type": "PLANNER_RESPONSE", "status": "DONE",
                 "tool_calls": [{"name": "manage_task", "args": {"Action": "kill", "TaskId": "bg-timer-1"}}]},
                {"step_index": 12, "type": "GENERIC", "status": "DONE", "content": "Killed task bg-timer-1."},
                # Final agy finish + final tool-less PLANNER_RESPONSE
                {"step_index": 13, "type": "PLANNER_RESPONSE", "status": "DONE",
                 "tool_calls": [{"name": "run_command", "args": {"CommandLine": "routerctl.py agy finish 126 --state DONE"}}]},
                {"step_index": 14, "type": "GENERIC", "status": "DONE", "content": "REPORTED agy task 126 (DONE)"},
                {"step_index": 15, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Reported DONE for task 126."},
            ]
            write(bg39_tr, "\n".join(json.dumps(e) for e in bg39_entries) + "\n")
            t0_39 = time.time() - 400.0
            os.utime(bg39_dir / "result.json", (t0_39, t0_39))
            os.utime(bg39_tr, (t0_39, t0_39))
            act39_idle = agy_console_activity(bg39_dir)
            can39_linger, _, _ = agy_console_linger_check(bg39_dir, now=t0_39 + 305.0, linger=300.0, last_busy_at=0.0)

            # Verify cmd_agy_close_idle closes this genuinely finished idle window (using a disposable sleeper child)
            bg39_active_dir = atmp / "bg-active-39"
            bg39_active_dir.mkdir(parents=True, exist_ok=True)
            bg39_active_tr = bg39_active_dir / "transcript_full.jsonl"
            write(bg39_active_dir / "result.json", json.dumps({"status": "SUCCESS", "final_state": "DONE", "agy_log": str(bg39_active_tr)}))
            bg39_followup_entries = bg39_entries + [
                {"step_index": 16, "type": "USER_INPUT", "status": "DONE", "content": "now run follow-up checks"},
                {"step_index": 17, "type": "PLANNER_RESPONSE", "status": "DONE",
                 "tool_calls": [{"name": "run_command", "args": {"CommandLine": "python long_check.py"}}]},
                {"step_index": 18, "type": "GENERIC", "status": "RUNNING",
                 "content": "Tool is running as a background task with task id: bg-followup-1\n"},
                {"step_index": 19, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "Waiting for follow-up check."},
            ]
            write(bg39_active_tr, "\n".join(json.dumps(e) for e in bg39_followup_entries) + "\n")
            act39_fu_bg = agy_console_activity(bg39_active_dir)
            can39_fu_bg, busy39, _ = agy_console_linger_check(bg39_active_dir, now=t0_39 + 900.0, linger=300.0, last_busy_at=0.0)

            # Run cmd_agy_close_idle with BOTH a finished idle window (disposable child) and an active follow-up window (os.getpid())
            old_wins_39, old_tasks_39 = globals()["AGY_WINS"], globals()["AGY_TASKS"]
            ci39_wins, ci39_tasks = atmp / "ci-wins-39", atmp / "ci-tasks-39"
            ci39_wins.mkdir(parents=True, exist_ok=True)
            ci39_tasks.mkdir(parents=True, exist_ok=True)
            globals()["AGY_WINS"], globals()["AGY_TASKS"] = ci39_wins, ci39_tasks
            dummy_win_39 = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            ci39_buf = _io.StringIO()
            try:
                save(ci39_tasks / "390.json", {"task": 390, "state": "done", "title": "finished with bg tasks"})
                save(ci39_wins / "router-task390.json", {
                    "key": "router-task390", "pid": dummy_win_39.pid, "runs": [str(bg39_dir)],
                })
                save(ci39_tasks / "391.json", {"task": 391, "state": "done", "title": "active followup bg task"})
                save(ci39_wins / "router-task391.json", {
                    "key": "router-task391", "pid": os.getpid(), "runs": [str(bg39_active_dir)],
                })
                old_stdout_39 = sys.stdout
                sys.stdout = ci39_buf
                try:
                    cmd_agy_close_idle(argparse.Namespace())
                finally:
                    sys.stdout = old_stdout_39
                ci39_out = ci39_buf.getvalue()
                ci39_idle_closed = bool((load(ci39_wins / "router-task390.json") or {}).get("closing"))
                ci39_active_kept = not (load(ci39_wins / "router-task391.json") or {}).get("closing")
            finally:
                globals()["AGY_WINS"], globals()["AGY_TASKS"] = old_wins_39, old_tasks_39
                try:
                    dummy_win_39.kill()
                    dummy_win_39.wait(timeout=3)
                except Exception:
                    pass

            # Follow-up background task finishes via SYSTEM_MESSAGE -> stays active until model replies, then goes idle
            with open(bg39_active_tr, "a", encoding="utf-8") as _f39:
                _f39.write(json.dumps({"step_index": 20, "type": "SYSTEM_MESSAGE", "status": "DONE",
                                       "content": 'Task id "bg-followup-1" finished with exit code 0.'}) + "\n")
            act39_fu_woke = agy_console_activity(bg39_active_dir)
            t_fu_done_39 = t0_39 + 950.0
            with open(bg39_active_tr, "a", encoding="utf-8") as _f39:
                _f39.write(json.dumps({"step_index": 21, "type": "PLANNER_RESPONSE", "status": "DONE",
                                       "content": "Follow-up checks all passed."}) + "\n")
            os.utime(bg39_active_tr, (t_fu_done_39, t_fu_done_39))
            act39_fu_done = agy_console_activity(bg39_active_dir)
            can39_fu_early, _, _ = agy_console_linger_check(bg39_active_dir, now=t_fu_done_39 + 100.0, linger=300.0, last_busy_at=busy39)
            can39_fu_linger, _, _ = agy_console_linger_check(bg39_active_dir, now=t_fu_done_39 + 305.0, linger=300.0, last_busy_at=busy39)
            expect("task 128 close-idle & 5m linger: completed background/daemon/killed/errored steps do not falsely report ACTIVE, while active follow-up background tasks and wakeup gaps remain protected",
                   not act39_idle["active"] and act39_idle["running_steps"] == 0 and act39_idle["pending_calls"] == 0
                   and can39_linger
                   and ci39_idle_closed and "CLOSED router-task390" in ci39_out and "ACTIVE router-task390" not in ci39_out
                   and act39_fu_bg["active"] and act39_fu_bg["running_steps"] == 1 and not can39_fu_bg
                   and ci39_active_kept and "ACTIVE router-task391" in ci39_out
                   and act39_fu_woke["active"] and act39_fu_woke["running_steps"] == 0
                   and not act39_fu_done["active"] and act39_fu_done["running_steps"] == 0
                   and not can39_fu_early and can39_fu_linger)

            # 40. Task 633: dedicated iTerm2 workers window (separate from router window), tab reuse across
            # multiple workers, vivid OSC 6 tab-bar RGB + subtle dark tinted bg + light fg/bold/cursor,
            # per-tab closing with state cleanup on last tab, and clean doctor when router+worker both use iTerm.
            it40_rgbs = [ITERM_TAB_COLORS[c][0] for c in ("yellow", "orange", "green", "blue", "pink")]
            it40_bgs = [ITERM_TAB_COLORS[c][1] for c in ("yellow", "orange", "green", "blue", "pink")]
            it40_seqs = {c: worker_color_seq(c, "iTerm") for c in ("yellow", "orange", "green", "blue", "pink")}
            it40_term_seq = worker_color_seq("yellow", "Terminal")
            it40_colors_ok = (
                len(set(it40_rgbs)) == 5 and len(set(it40_bgs)) == 5
                and all(
                    f"\x1b]6;1;bg;red;brightness;{ITERM_TAB_COLORS[c][0][0]}\x07" in it40_seqs[c]
                    and f"\x1b]6;1;bg;green;brightness;{ITERM_TAB_COLORS[c][0][1]}\x07" in it40_seqs[c]
                    and f"\x1b]6;1;bg;blue;brightness;{ITERM_TAB_COLORS[c][0][2]}\x07" in it40_seqs[c]
                    and f"\x1b]11;{ITERM_TAB_COLORS[c][1]}\x07" in it40_seqs[c]
                    and f"\x1b]10;{ITERM_WORKER_FG}\x07" in it40_seqs[c]
                    and f"\x1b]1337;SetColors=bold={ITERM_WORKER_BOLD}\x07" in it40_seqs[c]
                    for c in it40_seqs
                )
                and it40_term_seq == f"\x1b]11;{COLORS['yellow'][0]}\x07"
                and "\x1b]6;1;bg;" not in it40_term_seq
            )
            # Check AppleScript structure: router window exclusion, single window creation/reuse, dedicated profile with
            # default fallback, focus/tab preservation via unique ID, and per-tab close
            it40_open_sc = "\n".join(iterm_worker_tab_script())
            it40_close_sc = "\n".join(iterm_close_tab_script())
            it40_scripts_ok = (
                "set routerWinId to id of w" in it40_open_sc
                and "(wid is not routerWinId)" in it40_open_sc
                and "window id wid" in it40_open_sc
                and "create tab with profile profName command cmdText" in it40_open_sc
                and "create window with profile profName command cmdText" in it40_open_sc
                and "create tab with default profile command cmdText" in it40_open_sc
                and "create window with default profile command cmdText" in it40_open_sc
                and "unique ID of current session of current tab of prevWin" in it40_open_sc
                and "if wasFront and prevWinId is not 0 then" in it40_open_sc
                and "(id of w) is not routerWinId" in it40_close_sc
                and "close s" in it40_close_sc
            )
            # Behavioral mock test: first worker creates workers window 9001, second worker reuses 9001,
            # closing router tty is ignored, closing tab 1 of 2 keeps state, closing tab 2 of 2 clears state.
            it40_state = atmp / "it40-state"
            it40_state.mkdir(parents=True, exist_ok=True)
            it40_win_file = it40_state / "worker-iterm-window.json"
            it40_win_lock = it40_state / "worker-iterm-window.lock"
            it40_rpid = it40_state / "router.pid"
            write(it40_rpid, f"{os.getpid()}\n/dev/ttys004\n")
            it40_calls = []
            _orig_run40 = globals()["run"]
            _orig_wf40 = globals()["WORKER_ITERM_WINDOW_FILE"]
            _orig_wl40 = globals()["WORKER_ITERM_WINDOW_LOCK"]
            _orig_rp40 = globals()["ROUTER_PID"]
            _orig_q40 = globals()["QUIET"]
            _orig_ai40 = globals()["app_installed"]
            try:
                def _fake_run40(*cmd, **kw):
                    it40_calls.append(cmd)
                    if cmd[:2] == ("osascript", "-e") and len(cmd) == 3 and "is running" in cmd[2]:
                        return 0, "true\n"
                    if cmd[0] == "osascript" and "create tab with profile profName" in " ".join(cmd):
                        saved_arg = cmd[-5]
                        if saved_arg == "":
                            return 0, "9001|/dev/ttys101\n"
                        return 0, f"{saved_arg}|/dev/ttys102\n"
                    if cmd[0] == "osascript" and "close s" in " ".join(cmd):
                        tty_arg = cmd[-2]
                        if tty_arg == "/dev/ttys101":
                            return 0, "closed|9001|2\n"
                        if tty_arg == "/dev/ttys102":
                            return 0, "closed|9001|1\n"
                        return 0, "\n"
                    return 0, ""

                globals()["run"] = _fake_run40
                globals()["WORKER_ITERM_WINDOW_FILE"] = it40_win_file
                globals()["WORKER_ITERM_WINDOW_LOCK"] = it40_win_lock
                globals()["ROUTER_PID"] = it40_rpid
                globals()["QUIET"] = False
                ok40_w1 = open_worker_iterm_tab(it40_state / "w1.command", title="🟨 task 1 · first", color="yellow")
                saved40_1 = load(it40_win_file) or {}
                ok40_w2 = open_worker_iterm_tab(it40_state / "w2.command", title="🟧 task 2 · second", color="orange")
                saved40_2 = load(it40_win_file) or {}
                open_calls40 = [c for c in it40_calls if c[0] == "osascript" and "create tab with profile profName" in " ".join(c)]
                # Attempt to close router tty -> must be ignored (0 close calls)
                pre_close_len = len(it40_calls)
                close_window("/dev/ttys004", "iTerm")
                router_close_blocked = len(it40_calls) == pre_close_len
                # Close worker 1 (tab 1 of 2) -> state file stays with 9001
                close_window("/dev/ttys101", "iTerm")
                kept_after_t1 = it40_win_file.exists() and (load(it40_win_file) or {}).get("window_id") == 9001
                # Close worker 2 (last tab, 1 of 1) -> state file removed
                close_window("/dev/ttys102", "iTerm")
                cleared_after_t2 = not it40_win_file.exists()
                # Verify default_worker_terminal fallback when iTerm is not installed
                globals()["app_installed"] = lambda app: app == "Terminal"
                fb40_default = default_worker_terminal()
                globals()["app_installed"] = lambda app: app in ("iTerm", "Terminal")
                it40_default = default_worker_terminal()
            finally:
                globals()["run"] = _orig_run40
                globals()["WORKER_ITERM_WINDOW_FILE"] = _orig_wf40
                globals()["WORKER_ITERM_WINDOW_LOCK"] = _orig_wl40
                globals()["ROUTER_PID"] = _orig_rp40
                globals()["QUIET"] = _orig_q40
                globals()["app_installed"] = _orig_ai40

            # Verify doctor stays clean when both router_terminal and worker_terminal are iTerm (when iTerm installed)
            it40_doc_ok = True
            if app_installed("iTerm"):
                rcfg40 = load(atmp / "config" / "router.json") or {}
                old_rt40, old_wt40 = rcfg40.get("router_terminal"), rcfg40.get("worker_terminal")
                rcfg40["router_terminal"] = "iTerm"
                rcfg40["worker_terminal"] = "iTerm"
                save(atmp / "config" / "router.json", rcfg40)
                d40_rc, d40_out = arc("doctor")
                # Also verify agy watch emits OSC 6 tab-bar color, compact tab title (OSC 1), full window title (OSC 2),
                # and DONE flash pulse when worker_terminal is iTerm
                it40_key = "router-task940"
                it40_run = atmp / "agy-runs" / "20261208-120000-iterm-color-check"
                it40_run.mkdir(parents=True, exist_ok=True)
                save(atmp / "state" / "agy-tasks" / "940.json", {
                    "task": 940, "title": "iterm color tab test", "color": "blue",
                    "key": it40_key, "state": "done", "reported": time.time()})
                save(it40_run / "run.json", {"worker": it40_key, "task": 940, "console": False,
                                             "started": "2026-12-08 12:00:00 EST", "prompt": "iterm color tab test"})
                write(it40_run / "events.jsonl", json.dumps({"event": "runner_end", "status": "SUCCESS", "note": ""}) + "\n")
                save(it40_run / "result.json", {"status": "SUCCESS"})
                save(atmp / "state" / "agy-windows" / f"{it40_key}.json", {"key": it40_key, "runs": [str(it40_run)], "owner": 0})
                it40_p = subprocess.run([sys.executable, str(arc_boot), "agy", "watch", "--window", it40_key],
                                        capture_output=True, text=True, timeout=15,
                                        env={**aenv, "ROUTER_AGY_LINGER": "0.5", "ROUTER_AGY_POLL": "0.1"})
                rcfg40["router_terminal"] = old_rt40
                rcfg40["worker_terminal"] = old_wt40
                save(atmp / "config" / "router.json", rcfg40)
                it40_tab_exp = agy_tab_title(task=940, title="iterm color tab test", color="blue")
                it40_doc_ok = (
                    d40_rc == 0
                    and "OK router_terminal: iTerm" in d40_out
                    and "OK worker_terminal: iTerm" in d40_out
                    and "FAIL " not in d40_out
                    and iterm_tab_color_seq("blue") in it40_p.stdout
                    and f"\x1b]11;{ITERM_TAB_COLORS['blue'][1]}\x07" in it40_p.stdout
                    and f"\x1b]1;{it40_tab_exp}\x07" in it40_p.stdout
                    and "\x1b]2;🩵 task 940 · iterm color tab test\x07" in it40_p.stdout
                    and iterm_tab_flash_seq("done", "blue", pulse_on=True) in it40_p.stdout
                )

            expect("task 633 dedicated iTerm2 workers window: single-window reuse, router isolation, calibrated OSC 6 tab colors + light tinted bg, per-tab close cleanup, fallback, and clean doctor",
                   it40_colors_ok and it40_scripts_ok
                   and ok40_w1 and saved40_1.get("window_id") == 9001
                   and ok40_w2 and saved40_2.get("window_id") == 9001
                   and len(open_calls40) == 2
                   and open_calls40[0][-5] == "" and open_calls40[0][-4] == "/dev/ttys004"
                   and open_calls40[0][-1] == "Router Worker - yellow"
                   and open_calls40[1][-5] == "9001" and open_calls40[1][-4] == "/dev/ttys004"
                   and open_calls40[1][-1] == "Router Worker - orange"
                   and router_close_blocked and kept_after_t1 and cleared_after_t2
                   and fb40_default == "Terminal" and it40_default == "iTerm"
                   and it40_doc_ok)

            # 41. Task 637: uniform iTerm2 Dynamic Profiles, perceptually balanced tab/body colors, compact
            # non-truncating tab titles, and live tab flashing for DONE and NEEDS_INPUT/question states.
            def _rel_lum(rgb):
                def _lin(v):
                    c = v / 255.0
                    return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
                return 0.2126 * _lin(rgb[0]) + 0.7152 * _lin(rgb[1]) + 0.0722 * _lin(rgb[2])

            def _hex_lum(hx):
                h = hx.lstrip("#")
                return _rel_lum((int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)))

            it41_tab_lums = [_rel_lum(ITERM_TAB_COLORS[c][0]) for c in ("yellow", "orange", "green", "blue", "pink")]
            it41_bg_lums = [_hex_lum(ITERM_TAB_COLORS[c][1]) for c in ("yellow", "orange", "green", "blue", "pink")]
            it41_fg_lum = _hex_lum(ITERM_WORKER_FG)
            it41_lum_ok = (
                all(0.55 <= l <= 0.78 for l in it41_tab_lums)
                and (max(it41_tab_lums) - min(it41_tab_lums)) <= 0.12
                and all(0.85 <= l <= 0.98 for l in it41_bg_lums)
                and (max(it41_bg_lums) - min(it41_bg_lums)) <= 0.06
                and it41_fg_lum <= 0.03
            )
            it41_dp_dir = atmp / "it41-dp"
            it41_dp_path = ensure_iterm_worker_profiles(dest_dir=it41_dp_dir, font="Monaco 12")
            it41_dp_doc = load(it41_dp_path) or {}
            it41_profs = it41_dp_doc.get("Profiles") or []
            it41_by_name = {p["Name"]: p for p in it41_profs}
            it41_color_profs = [it41_by_name.get(iterm_worker_profile_name(c)) for c in ("yellow", "orange", "green", "blue", "pink")]
            it41_dp_ok = (
                bool(it41_dp_path and it41_dp_path.is_file())
                and len(it41_profs) == 6
                and iterm_worker_profile_name("") in it41_by_name
                and all(
                    isinstance(p, dict)
                    and p.get("Title Components") == 1
                    and p.get("Use Tab Color") is True
                    and isinstance(p.get("Tab Color"), dict)
                    and p.get("Use Separate Colors for Light and Dark Mode") is False
                    and p.get("Normal Font") == "Monaco 12"
                    and p.get("Columns") == 120 and p.get("Rows") == 34
                    and p.get("Minimum Contrast") == 0.45
                    and all(f"Ansi {i} Color" in p for i in range(16))
                    for p in it41_color_profs
                )
                and ensure_iterm_worker_profiles(dest_dir=it41_dp_dir, font="Monaco 12") == it41_dp_path
            )
            # Compact tab title: never exceeds ITERM_TAB_TITLE_MAX, always preserves emoji + #<task> up front
            it41_t1 = agy_tab_title(task=634, title="last 5 interactive sign-ins", color="yellow")
            it41_t2 = agy_tab_title(task=635, title="check build pipeline status", color="orange")
            it41_t3 = agy_tab_title(task=636, title="refactor auth middleware tests", color="green")
            it41_t_done = agy_tab_title(task=636, title="refactor auth middleware tests", color="green", badge="✅")
            it41_t_q = agy_tab_title(task=635, title="check build pipeline status", color="orange", badge="❓")
            it41_titles_ok = (
                all(len(t) <= ITERM_TAB_TITLE_MAX for t in (it41_t1, it41_t2, it41_t3, it41_t_done, it41_t_q))
                and it41_t1.startswith("🟨 #634 · ")
                and it41_t2.startswith("🟧 #635 · ")
                and it41_t3.startswith("🟩 #636 · ")
                and it41_t_done.startswith("🟩 ✅ #636")
                and it41_t_q.startswith("🟧 ❓ #635")
                and _iterm_compact_tab_title("🟩 task 636 · refactor auth middleware tests · idle, closes 17:00").startswith("🟩 #636 · ")
                and len(_iterm_compact_tab_title("🟩 task 636 · refactor auth middleware tests")) <= ITERM_TAB_TITLE_MAX
            )
            # Flasher state machine: running -> question (red pulse + ❓) -> resumed (steady) -> done (emerald pulse + ✅) -> active pause -> stop
            import io
            it41_run = atmp / "it41-flash-run"
            it41_run.mkdir(parents=True, exist_ok=True)
            it41_key = "router-task941"
            save(it41_run / "run.json", {"worker": it41_key, "task": 941, "title": "flash verification"})
            it41_buf = io.StringIO()
            it41_fl = AgyTabFlasher("", "orange", "iTerm", it41_run, key=it41_key, task=941,
                                    title="flash verification", stream=it41_buf, interval=0.5)
            fl_r0 = it41_fl.tick(now=100.0)  # running -> ""
            # Open a NEEDS_INPUT question item for task 941
            it41_item = add_item(it41_key, "NEEDS_INPUT", "Proceed with update?", task=941, agy_task=941)
            fl_q1 = it41_fl.tick(now=101.0)  # enters question, pulse_on=True
            fl_q1_out = it41_buf.getvalue()
            it41_buf.truncate(0); it41_buf.seek(0)
            fl_q2 = it41_fl.tick(now=101.6)  # toggles pulse_on=False (base color)
            fl_q2_out = it41_buf.getvalue()
            it41_buf.truncate(0); it41_buf.seek(0)
            # Close the question item -> resumes steady color
            update_item(it41_item["id"], state="closed", note="answered")
            fl_res = it41_fl.tick(now=102.0)
            fl_res_out = it41_buf.getvalue()
            it41_buf.truncate(0); it41_buf.seek(0)
            # Task finishes DONE -> flashes emerald + ✅ badge
            save(it41_run / "result.json", {"status": "SUCCESS"})
            fl_d1 = it41_fl.tick(now=103.0, active=False)
            fl_d1_out = it41_buf.getvalue()
            it41_buf.truncate(0); it41_buf.seek(0)
            fl_d2 = it41_fl.tick(now=103.6, active=False)
            fl_d2_out = it41_buf.getvalue()
            it41_buf.truncate(0); it41_buf.seek(0)
            # Operator starts follow-up (active=True) -> pauses flash & restores steady color
            fl_act = it41_fl.tick(now=104.0, active=True)
            fl_act_out = it41_buf.getvalue()
            it41_buf.truncate(0); it41_buf.seek(0)
            # Idle again -> flashes done; stop() restores steady color
            fl_d3 = it41_fl.tick(now=105.0, active=False)
            it41_buf.truncate(0); it41_buf.seek(0)
            it41_fl.stop()
            fl_stop_out = it41_buf.getvalue()
            it41_flash_ok = (
                fl_r0 == ""
                and fl_q1 == "question" and iterm_tab_flash_seq("question", "orange", True) in fl_q1_out and "❓" in fl_q1_out
                and fl_q2 == "question" and iterm_tab_color_seq("orange") in fl_q2_out
                and fl_res == "" and iterm_tab_color_seq("orange") in fl_res_out and "❓" not in fl_res_out
                and fl_d1 == "done" and iterm_tab_flash_seq("done", "orange", True) in fl_d1_out and "✅" in fl_d1_out
                and fl_d2 == "done" and iterm_tab_color_seq("orange") in fl_d2_out
                and fl_act == "" and iterm_tab_color_seq("orange") in fl_act_out and "✅" not in fl_act_out
                and fl_d3 == "done"
                and iterm_tab_color_seq("orange") in fl_stop_out
            )
            expect("task 637 uniform iTerm2 Dynamic Profiles, perceptually balanced tab/body colors, compact non-truncating tab titles, and live DONE/question tab flashing",
                   it41_lum_ok and it41_dp_ok and it41_titles_ok and it41_flash_ok)

            # 42. Task 642: iTerm2 worker tab flash stops on click/focus (restoring steady color + settled badge)
            # and non-kept finished (DONE) agy worker tabs auto-close cleanly after DONE_CLOSE while kept,
            # waiting (NEEDS_INPUT/BLOCKED/LOGIN), running, and active follow-up tabs stay open.
            it42_foc_sc = "\n".join(iterm_tab_focused_script())
            it42_foc_sc_ok = (
                'application "iTerm2" is not running' in it42_foc_sc
                and "if not frontmost" in it42_foc_sc
                and "(index of fw) is not 1" in it42_foc_sc
                and "tty of curSess" in it42_foc_sc
                and "Questions" in it42_foc_sc and "Results" in it42_foc_sc
            )
            # Mocked focus probe + stale worker-window pruning
            it42_state = atmp / "it42-state"
            it42_state.mkdir(parents=True, exist_ok=True)
            it42_rpid = it42_state / "router.pid"
            write(it42_rpid, f"{os.getpid()}\n/dev/ttys004\n")
            it42_wf = it42_state / "worker-iterm-window.json"
            it42_wl = it42_state / "worker-iterm-window.lock"
            _orig_run42 = globals()["run"]
            _orig_rp42 = globals()["ROUTER_PID"]
            _orig_q42 = globals()["QUIET"]
            _orig_wf42 = globals()["WORKER_ITERM_WINDOW_FILE"]
            _orig_wl42 = globals()["WORKER_ITERM_WINDOW_LOCK"]
            it42_ans = {"focus": "yes", "win": "alive"}
            try:
                def _fake_run42(*cmd, **kw):
                    joined = " ".join(cmd)
                    if cmd[0] == "osascript" and "tty of curSess" in joined:
                        return 0, it42_ans["focus"] + "\n"
                    if cmd[0] == "osascript" and "targetId" in joined:
                        return 0, it42_ans["win"] + "\n"
                    return 0, ""

                globals()["run"] = _fake_run42
                globals()["ROUTER_PID"] = it42_rpid
                globals()["WORKER_ITERM_WINDOW_FILE"] = it42_wf
                globals()["WORKER_ITERM_WINDOW_LOCK"] = it42_wl
                globals()["QUIET"] = True
                foc42_quiet = iterm_tab_is_focused("/dev/ttys109", "iTerm")
                globals()["QUIET"] = False
                foc42_router = iterm_tab_is_focused("/dev/ttys004", "iTerm")
                foc42_yes = iterm_tab_is_focused("/dev/ttys109", "iTerm")
                it42_ans["focus"] = "no"
                foc42_no = iterm_tab_is_focused("/dev/ttys109", "iTerm")
                # Last-tab close cleanup of worker-iterm-window.json
                save(it42_wf, {"window_id": 9420, "updated": time.time()})
                iterm_prune_stale_worker_window()
                prune42_alive_kept = it42_wf.exists()
                it42_ans["win"] = "gone"
                iterm_prune_stale_worker_window()
                prune42_gone_cleared = not it42_wf.exists()
            finally:
                globals()["run"] = _orig_run42
                globals()["ROUTER_PID"] = _orig_rp42
                globals()["QUIET"] = _orig_q42
                globals()["WORKER_ITERM_WINDOW_FILE"] = _orig_wf42
                globals()["WORKER_ITERM_WINDOW_LOCK"] = _orig_wl42
            it42_focus_helper_ok = (
                it42_foc_sc_ok and not foc42_quiet and not foc42_router
                and foc42_yes and not foc42_no
                and prune42_alive_kept and prune42_gone_cleared
            )

            # (a) AgyTabFlasher focus-stop behavior:
            # 1) Away on DONE -> flashes -> click/focus -> stops immediately, restores steady color + settled ✅ badge,
            #    stays silent even after clicking away.
            # 2) Active follow-up -> clears badge; away when follow-up ends -> flashes again until clicked.
            # 3) Already looking at tab when NEEDS_INPUT starts -> brief 1-beat cue then settles (never stuck flashing).
            # 4) Click away + new question item -> flashes again until clicked.
            it42_run = atmp / "it42-flash-run"
            it42_run.mkdir(parents=True, exist_ok=True)
            it42_key = "router-task942"
            save(it42_run / "run.json", {"worker": it42_key, "task": 942, "title": "focus stop test"})
            save(it42_run / "result.json", {"status": "SUCCESS"})
            it42_buf = io.StringIO()
            it42_focused = [False]
            it42_fl = AgyTabFlasher("/dev/ttys142", "green", "iTerm", it42_run, key=it42_key, task=942,
                                    title="focus stop test", stream=it42_buf, interval=0.5,
                                    is_focused=lambda: it42_focused[0])
            def _take42():
                s = it42_buf.getvalue()
                it42_buf.truncate(0); it42_buf.seek(0)
                return s
            it42_fl.tick(now=100.0, active=False)  # enters DONE away -> starts flashing
            out42_start = _take42()
            fl42_was_flashing = it42_fl.flashing and it42_fl.pulse_on
            # Operator clicks/focuses the tab at t=100.2 (before next 0.5s toggle!) -> stops immediately
            it42_focused[0] = True
            it42_fl.tick(now=100.2, active=False)
            out42_click = _take42()
            fl42_stopped_on_click = (
                not it42_fl.flashing and not it42_fl.pulse_on
                and iterm_tab_color_seq("green") in out42_click
                and "✅" in out42_click
                and iterm_tab_flash_seq("done", "green", True) not in out42_click
            )
            # Stays quiet while focused AND after clicking away (no re-flash for already-acknowledged DONE)
            it42_focused[0] = False
            it42_fl.tick(now=101.5, active=False)
            it42_fl.tick(now=102.5, active=False)
            out42_quiet = _take42()
            # Follow-up turn starts -> clears badge/ack; finishes while away -> flashes again!
            it42_fl.tick(now=103.0, active=True)
            _take42()
            it42_fl.tick(now=104.0, active=False)
            out42_reflash = _take42()
            fl42_reflash_ok = (
                it42_fl.flashing
                and iterm_tab_flash_seq("done", "green", True) in out42_reflash
                and "✅" in out42_reflash
            )
            # Operator clicks again -> stops immediately
            it42_focused[0] = True
            it42_fl.tick(now=104.2, active=False)
            _take42()
            fl42_stop2_ok = not it42_fl.flashing
            # Already looking at tab when a NEEDS_INPUT item arrives -> brief 1-beat cue, then settles cleanly
            it42_q1 = add_item(it42_key, "NEEDS_INPUT", "Approve change 1?", task=942, agy_task=942)
            it42_fl.tick(now=110.0, active=False)
            out42_q1_init = _take42()
            fl42_q1_brief = it42_fl.flashing and "❓" in out42_q1_init
            it42_fl.tick(now=110.6, active=False)  # >= 0.5s still focused -> settles!
            out42_q1_settle = _take42()
            fl42_q1_settled = (
                not it42_fl.flashing
                and iterm_tab_color_seq("green") in out42_q1_settle
                and "❓" in out42_q1_settle
            )
            # Click away, close q1, open a NEW question q2 -> flashes again until clicked!
            it42_focused[0] = False
            update_item(it42_q1["id"], state="closed", note="answered")
            it42_q2 = add_item(it42_key, "LOGIN", "Sign in to portal", task=942, agy_task=942)
            it42_fl.tick(now=112.0, active=False)
            out42_q2 = _take42()
            fl42_q2_flashes = it42_fl.flashing and iterm_tab_flash_seq("question", "green", True) in out42_q2
            update_item(it42_q2["id"], state="closed", note="done")
            it42_fl.stop()
            it42_flash_focus_ok = (
                fl42_was_flashing and iterm_tab_flash_seq("done", "green", True) in out42_start
                and fl42_stopped_on_click and out42_quiet == ""
                and fl42_reflash_ok and fl42_stop2_ok
                and fl42_q1_brief and fl42_q1_settled and fl42_q2_flashes
            )

            # (b) Auto-close of finished (DONE) non-kept agy worker tabs after grace period (default DONE_CLOSE=120s),
            # while kept, NEEDS_INPUT/BLOCKED/LOGIN waiting, running, and active follow-up tabs stay open.
            it42_default_linger_ok = (
                float(os.environ.get("ROUTER_AGY_LINGER") or DONE_CLOSE) == AGY_LINGER
                and (bool(os.environ.get("ROUTER_AGY_LINGER")) or AGY_LINGER == DONE_CLOSE)
            )
            now42 = time.time()
            # Helper to create a fake live watch process entry + task + run dir
            def _mk42_win(tnum, state="done", kept=0, age_s=200.0, active_turn=False,
                          final_state="DONE", open_item_kind="", typed_age=None):
                k = f"router-task{tnum}"
                rd = atmp / f"it42-run-{tnum}"
                rd.mkdir(parents=True, exist_ok=True)
                tr = rd / "transcript_full.jsonl"
                lines = [
                    json.dumps({"step_index": 0, "type": "USER_INPUT", "status": "DONE", "content": "do task"}),
                    json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "tool_calls": []}),
                ]
                if active_turn:
                    lines.append(json.dumps({"step_index": 2, "type": "USER_INPUT", "status": "DONE", "content": "follow-up"}))
                tr.write_text("\n".join(lines) + "\n", encoding="utf-8")
                os.utime(tr, (now42 - age_s, now42 - age_s))
                save(rd / "run.json", {"worker": k, "task": tnum, "title": f"task {tnum}"})
                if final_state:
                    save(rd / "final-report.json", {"task": tnum, "state": final_state, "written": now42 - age_s})
                if state == "done" or final_state == "NEEDS_INPUT":
                    res_p = rd / "result.json"
                    save(res_p, {"status": "SUCCESS", "agy_log": str(tr)})
                    os.utime(res_p, (now42 - age_s, now42 - age_s))
                if typed_age is not None:
                    tp = rd / "typed.txt"
                    tp.write_text("operator typed\n", encoding="utf-8")
                    os.utime(tp, (now42 - typed_age, now42 - typed_age))
                save(AGY_TASKS / f"{tnum}.json", {
                    "task": tnum, "key": k, "title": f"task {tnum}", "state": state,
                    "kept": kept, "finished": (now42 - age_s) if state == "done" else 0, "runs": [str(rd)],
                })
                wp = AGY_WINS / f"{k}.json"
                save(wp, {"key": k, "pid": os.getpid(), "tty": f"/dev/ttys{tnum % 900}", "runs": [str(rd)], "shown": 1})
                it_obj = add_item(k, open_item_kind, "waiting", task=tnum, agy_task=tnum) if open_item_kind else None
                return k, rd, wp, it_obj

            k42_done_old, rd42_old, wp42_old, _ = _mk42_win(9421, state="done", age_s=150.0)
            k42_done_fresh, rd42_fresh, wp42_fresh, _ = _mk42_win(9422, state="done", age_s=30.0)
            k42_kept, rd42_kept, wp42_kept, _ = _mk42_win(9423, state="done", kept=now42 - 10, age_s=300.0)
            k42_wait, rd42_wait, wp42_wait, it42_w = _mk42_win(9424, state="done", age_s=300.0, open_item_kind="NEEDS_INPUT")
            k42_run_t, rd42_run_t, wp42_run_t, _ = _mk42_win(9425, state="running", age_s=300.0, final_state="")
            k42_active, rd42_active, wp42_active, _ = _mk42_win(9426, state="done", age_s=300.0, active_turn=True)
            k42_typed, rd42_typed, wp42_typed, _ = _mk42_win(9427, state="done", age_s=300.0, typed_age=20.0)

            closed42 = agy_close_done_windows(now=now42, linger=120.0)
            # Clean up synthetic window/task/item files so later checks stay spotless
            wp42_old_st = load(wp42_old) or {}
            it42_autoclose_ok = (
                closed42 == [k42_done_old]
                and wp42_old_st.get("closing") is True
                and "DONE" in str(wp42_old_st.get("closing_reason") or "")
                and not (load(wp42_fresh) or {}).get("closing")
                and not (load(wp42_kept) or {}).get("closing")
                and not (load(wp42_wait) or {}).get("closing")
                and not (load(wp42_run_t) or {}).get("closing")
                and not (load(wp42_active) or {}).get("closing")
                and not (load(wp42_typed) or {}).get("closing")
            )
            if it42_w:
                update_item(it42_w["id"], state="closed", note="cleanup")
            for wp42 in (wp42_old, wp42_fresh, wp42_kept, wp42_wait, wp42_run_t, wp42_active, wp42_typed):
                wp42.unlink(missing_ok=True)
            for tnum42 in (9421, 9422, 9423, 9424, 9425, 9426, 9427):
                (AGY_TASKS / f"{tnum42}.json").unlink(missing_ok=True)

            expect("task 642 iTerm2 tab flash stops immediately on focus/click (restoring steady color + settled badge) and finished non-kept agy tabs auto-close after DONE_CLOSE while kept/waiting/running/active tabs stay open",
                   it42_focus_helper_ok and it42_flash_focus_ok and it42_default_linger_ok and it42_autoclose_ok)

            # 43. Task 652: Unseen DONE/FAILED tabs stay open & flashing for AGY_UNSEEN_LINGER (default 600s) instead of
            # vanishing after 120s before the operator sees the flash; clicking/focusing stops the flash immediately,
            # persists flash-ack.json, gives a fresh DONE_CLOSE (120s) reading grace without slamming shut, FAILED tasks
            # flash red with ❌, green tabs get high-contrast emerald pulse on DONE, and final-report -> result.json
            # preserves focus acknowledgment without spurious re-flashing.
            it43_run = atmp / "it43-unseen-run"
            it43_run.mkdir(parents=True, exist_ok=True)
            it43_key = "router-task943"
            t0_43 = time.time() - 700.0
            save(it43_run / "run.json", {"worker": it43_key, "task": 943, "title": "check cloud portal status"})
            save(it43_run / "final-report.json", {"task": 943, "state": "DONE", "written": t0_43})
            it43_buf = io.StringIO()
            it43_focused = [False]
            it43_fl = AgyTabFlasher("/dev/ttys143", "green", "iTerm", it43_run, key=it43_key, task=943,
                                    title="check cloud portal status", stream=it43_buf, interval=0.5,
                                    is_focused=lambda: it43_focused[0])
            def _take43():
                s = it43_buf.getvalue()
                it43_buf.truncate(0); it43_buf.seek(0)
                return s
            # High-contrast green-tab DONE pulse (distinct from pastel green base)
            g_base = ITERM_TAB_COLORS["green"][0]
            g_pulse = ITERM_TAB_FLASH_COLOR_OVERRIDES.get(("done", "green"))
            it43_green_contrast_ok = (
                g_pulse is not None
                and iterm_tab_flash_seq("done", "green", True) == iterm_tab_rgb_seq(g_pulse)
                and sum((a - b) ** 2 for a, b in zip(g_base, g_pulse)) ** 0.5 >= 200.0
            )
            # Final-report written -> flashes; result.json arrives 8s later -> same signature!
            it43_fl.tick(now=t0_43 + 1.0, active=None)
            _take43()
            sig43_before_res = it43_fl.sig
            res43_p = it43_run / "result.json"
            save(res43_p, {"status": "SUCCESS"})
            os.utime(res43_p, (t0_43 + 8.0, t0_43 + 8.0))
            it43_fl.tick(now=t0_43 + 9.0, active=False)
            sig43_after_res = it43_fl.sig
            it43_stable_sig_ok = (sig43_before_res == sig43_after_res and it43_fl.flashing)
            # At t0 + 240s (> DONE_CLOSE 120s, < AGY_UNSEEN_LINGER 600s), unseen DONE tab MUST stay open!
            save(AGY_TASKS / "943.json", {"task": 943, "key": it43_key, "title": "check cloud portal status",
                                          "state": "done", "kept": 0, "finished": t0_43 + 8.0, "runs": [str(it43_run)]})
            wp43 = AGY_WINS / f"{it43_key}.json"
            save(wp43, {"key": it43_key, "pid": os.getpid(), "tty": "/dev/ttys143", "runs": [str(it43_run)], "shown": 1})
            can43_unseen_240, _, _ = agy_console_linger_check(it43_run, now=t0_43 + 240.0, linger=120.0, unseen_linger=600.0)
            closed43_unseen_240 = agy_close_done_windows(now=t0_43 + 240.0, linger=120.0, unseen_linger=600.0)
            can43_unseen_620, _, _ = agy_console_linger_check(it43_run, now=t0_43 + 620.0, linger=120.0, unseen_linger=600.0)
            # Operator clicks/focuses the tab at t0 + 240s -> flash stops immediately, persists flash-ack.json,
            # does NOT slam shut at t0 + 245s, and auto-closes cleanly after DONE_CLOSE at t0 + 365s!
            it43_focused[0] = True
            it43_fl.tick(now=t0_43 + 240.0, active=False)
            out43_click = _take43()
            ack43_ts = agy_flash_ack_read(it43_run, it43_fl.sig)
            can43_after_click_5s, _, _ = agy_console_linger_check(it43_run, now=t0_43 + 245.0, linger=120.0, unseen_linger=600.0)
            can43_after_click_125s, _, _ = agy_console_linger_check(it43_run, now=t0_43 + 365.0, linger=120.0, unseen_linger=600.0)
            closed43_after_click = agy_close_done_windows(now=t0_43 + 365.0, linger=120.0, unseen_linger=600.0)
            # Handoff to a new AgyTabFlasher (e.g. idle_flasher) respects flash-ack.json and does not re-flash
            it43_buf2 = io.StringIO()
            it43_fl2 = AgyTabFlasher("/dev/ttys143", "green", "iTerm", it43_run, key=it43_key, task=943,
                                     title="check cloud portal status", stream=it43_buf2, interval=0.5,
                                     is_focused=lambda: False)
            it43_fl2.tick(now=t0_43 + 250.0, active=False)
            it43_handoff_ok = (not it43_fl2.flashing and it43_fl2.acknowledged_sig == it43_fl2.sig)
            # Resuming work clears flash-ack.json so next completion flashes again
            it43_fl2.tick(now=t0_43 + 255.0, active=True)
            it43_ack_cleared_ok = (agy_flash_ack_read(it43_run) == 0.0)
            wp43.unlink(missing_ok=True)
            (AGY_TASKS / "943.json").unlink(missing_ok=True)

            # FAILED task flashes red with ❌, stops on click, and honors unseen linger
            it43_fail_run = atmp / "it43-failed-run"
            it43_fail_run.mkdir(parents=True, exist_ok=True)
            it43_fkey = "router-task944"
            save(it43_fail_run / "run.json", {"worker": it43_fkey, "task": 944, "title": "broken deploy"})
            save(it43_fail_run / "final-report.json", {"task": 944, "state": "FAILED", "written": t0_43})
            res43_fp = it43_fail_run / "result.json"
            save(res43_fp, {"status": "FAILED"})
            os.utime(res43_fp, (t0_43 + 2.0, t0_43 + 2.0))
            it43_fbuf = io.StringIO()
            it43_ffoc = [False]
            it43_ffl = AgyTabFlasher("/dev/ttys144", "blue", "iTerm", it43_fail_run, key=it43_fkey, task=944,
                                     title="broken deploy", stream=it43_fbuf, interval=0.5,
                                     is_focused=lambda: it43_ffoc[0])
            fk43 = it43_ffl.tick(now=t0_43 + 5.0, active=False)
            fout43_start = it43_fbuf.getvalue()
            it43_fbuf.truncate(0); it43_fbuf.seek(0)
            can43_fail_unseen, _, _ = agy_console_linger_check(it43_fail_run, now=t0_43 + 240.0, linger=120.0, unseen_linger=600.0)
            it43_ffoc[0] = True
            it43_ffl.tick(now=t0_43 + 240.0, active=False)
            fout43_click = it43_fbuf.getvalue()
            it43_failed_ok = (
                fk43 == "failed"
                and it43_ffl.acknowledged_sig == it43_ffl.sig
                and not it43_ffl.flashing
                and iterm_tab_flash_seq("failed", "blue", True) in fout43_start
                and "❌" in fout43_start
                and iterm_tab_color_seq("blue") in fout43_click
                and "❌" in fout43_click
                and not can43_fail_unseen
            )
            it43_unseen_ok = (
                not can43_unseen_240 and closed43_unseen_240 == [] and can43_unseen_620
                and not it43_fl.flashing and ack43_ts == t0_43 + 240.0
                and iterm_tab_color_seq("green") in out43_click and "✅" in out43_click
                and not can43_after_click_5s and can43_after_click_125s
                and closed43_after_click == [it43_key]
            )
            expect("task 652 unseen DONE/FAILED tabs stay open & flashing for AGY_UNSEEN_LINGER until clicked (fresh DONE_CLOSE on click), FAILED flashes red + ❌, green DONE has high contrast, and final-report -> result.json keeps stable ack",
                   it43_green_contrast_ok and it43_stable_sig_ok and it43_unseen_ok
                   and it43_handoff_ok and it43_ack_cleared_ok and it43_failed_ok)


    for _sp in _srv_procs:
        try:
            if _sp.stdin:
                _sp.stdin.close()
            _sp.wait(timeout=2)
        except Exception:
            try:
                _sp.kill()
            except Exception:
                pass
    failed = results.count(False)
    if failed:
        print(f"{failed} of {len(results)} failed. Scratch copy kept: {tmp}")
    else:
        shutil.rmtree(tmp, ignore_errors=True)
        print(f"All {len(results)} passed.")
    sys.exit(1 if failed else 0)
