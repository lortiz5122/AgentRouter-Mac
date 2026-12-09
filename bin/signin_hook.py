#!/usr/bin/env python3
"""PreToolUse hook for worker windows. Holds back any tool call that triggers an interactive sign-in
when the worker has not alerted the operator via `routerctl signin` in the last SIGNIN_FRESH seconds.

Inspects shell commands, inline interpreter code (`python -c`, `pwsh -Command`, `bash -c`, heredocs),
script files executed by the command, and browser MCP calls. A call that executes a sign-in is blocked
until `signin` runs. A call that only mentions a sign-in (grep, echo, commit message, file write) is
held once and allowed if retried unchanged within RETRY_PASS seconds. Stdlib-only for minimal latency;
any unexpected error fails open so it never breaks non-sign-in tool calls."""
import hashlib
import json
import os
import re
import shlex
import sys
import time


HOME = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SIGNIN = os.path.join(HOME, "state", "signin")
SIGNIN_FRESH, RETRY_PASS = 1800, 600

# A page that is a sign-in, opened in a browser by a command or a browser tool.
PAGES = (r"(login\.microsoftonline\.(com|us)|login\.microsoft\.com|login\.live\.com|microsoft\.com/devicelogin|"
         r"aka\.ms/devicelogin|accounts\.google\.com|github\.com/login|dash\.cloudflare\.com/oauth2|"
         r"auth0\.com/authorize|okta\.com/oauth2)")
# Authenticated cloud portals that 302-redirect an unauthenticated devtools browser profile directly to an IdP sign-in.
PROTECTED_PORTALS = (
    r"(portal\.azure\.(us|com)|admin\.microsoft\.(us|com)|admin\.cloud\.microsoft|"
    r"portal\.office365\.(us|com)|console\.aws\.amazon\.com|console\.cloud\.google\.com|"
    r"dash\.cloudflare\.com|[a-z0-9-]+\.sharepoint\.(us|com))"
)
UNAUTH_BROWSER_MCP = re.compile(r"^(firefox|chrome)[-_]devtools$", re.I)
# Cmdlets that sign in interactively, unless they carry a flag that signs in without a person.
CMDLETS = [
    (r"\bConnect-AzAccount\b", r"-(Identity|ServicePrincipal|AccessToken|CertificateThumbprint|FederatedToken)\b"),
    (r"\bConnect-MgGraph\b", r"-(AccessToken|Identity|CertificateThumbprint|Certificate|ClientSecretCredential|"
                             r"EnvironmentVariable)\b"),
    (r"\bConnect-(ExchangeOnline|IPPSSession|MicrosoftTeams|PnPOnline|AzureAD|MsolService|SPOService)\b",
     r"-(AccessToken|CertificateThumbprint|Certificate|ManagedIdentity|ClientSecret)\b"),
]
# Command lines that sign in: (pattern, flags that make it sign in without a person).
CLI = [
    (r"\baz\s+login\b", r"--(identity|service-principal)\b"),
    (r"\b(wrangler(@\S+)?\s+login|gh\s+auth\s+login|gcloud\s+auth\s+(application-default\s+)?login|firebase\s+login|"
     r"vercel\s+login|npm\s+login|cloudflared\s+access\s+login|aws\s+sso\s+login)\b", None),
]
# Calls in code that open an interactive sign-in (MSAL, Azure Identity, interactive browser auth helpers).
CALLS = [r"(?<!def )\bsign_in_in_browser\s*\(", r"(?<!def )\bacquire_token_interactive\s*\(",
         r"(?<!def )\b(initiate_device_flow|acquire_token_by_device_flow)\s*\(",
         r"\b(InteractiveBrowserCredential|InteractiveBrowserBrokerCredential|DeviceCodeCredential)\s*\("]
OPENERS = r"\b(open|xdg-open|Start-Process|saps|start|webbrowser\.open(_new_tab|_new)?|webbrowser\.get)\b"
# Every word above, anywhere in a call's text: a call that only mentions one is held once, then goes through.
MENTIONS = CMDLETS + CLI + [(p, None) for p in CALLS + [PAGES]]

# Any of the words above: only lines with one are read closely.
TRIGGER = re.compile("|".join(p for p, _ in MENTIONS), re.I)

INTERPRETERS = {"python", "pwsh", "powershell", "bash", "sh", "zsh", "dash", "ksh", "node", "osascript", "ruby", "perl"}
SHELLS = {"bash", "sh", "zsh", "dash", "ksh"}
# Commands whose arguments are data: what they are given only mentions a sign-in.
DATA = {"grep", "egrep", "fgrep", "rg", "ag", "ack", "echo", "printf", "cat", "sed", "awk", "gawk", "head", "tail",
        "less", "more", "git", "jq", "wc", "sort", "uniq", "diff", "find", "ls", "tee", "cut", "tr", "column", "nl",
        "strings", "file", "stat", "bat", "true", ":", "test", "[", "[[", "read", "export", "local", "declare",
        "printenv", "which", "type", "man", "mkdir", "rm", "cp", "mv", "touch", "chmod", "ln", "basename", "dirname",
        "realpath", "readlink", "pbcopy", "base64", "shasum", "md5", "gzip", "zip", "tar", "xxd", "od"}
WRAPPERS = {"sudo", "time", "nohup", "exec", "command", "builtin", "nice", "caffeinate", "if", "then", "else", "elif",
            "do", "while", "until", "!", "{", "}", "env", "xargs", "timeout", "gtimeout", "doas", "arch", "noglob"}
# Commands that run another command: the subcommand that does it (`uv run`, `pnpm dlx`); npx and bunx need none.
RUNNERS = {"uv": {"run"}, "poetry": {"run"}, "pipenv": {"run"}, "pdm": {"run"}, "hatch": {"run"}, "npx": set(),
           "bunx": set(), "pnpm": {"dlx", "exec"}, "yarn": {"dlx", "exec"}, "npm": {"exec"}}
SCRIPT_EXT = (".py", ".ps1", ".psm1", ".sh", ".bash", ".zsh", ".js", ".mjs", ".cjs", ".ts", ".rb", ".pl", ".command")
MAX_SCRIPT = 2_000_000
SCANNED_PATH = os.path.join(SIGNIN, "scanned.json")  # what each script file read so far runs, by its hash
SCANNED = {}


def _quoted(line, pos, is_ps=False):
    """True when pos is inside a quoted string on its line: the words are a string's text, not code that runs."""
    single = double = escaped = False
    for ch in line[:pos]:
        if escaped:
            escaped = False
            continue
        if is_ps:
            if ch == "`" and double:
                escaped = True
                continue
        elif ch == "\\" and (single or double):
            escaped = True
            continue
        if ch == "'" and not double:
            single = not single
        elif ch == '"' and not single:
            double = not double
    return single or double


def _command(line, pos):
    """True when the word at pos is where a command starts (`Connect-MgGraph ...`, `$c = Connect-AzAccount`,
    `try { Connect-MgGraph }`), not an argument of another one (`Get-Help Connect-AzAccount`)."""
    before = line[:pos].rstrip()
    return not before or before[-1] in ";|{(=&" or re.search(r"\b(try|else|do|then|-and|-or)$", before, re.I)


def scan_code(text, is_ps=False):
    """The sign-in a piece of code runs (PowerShell, Python or another script), or "". Comments, docstrings,
    here-strings and quoted strings only mention a sign-in, so they are left out."""
    if not TRIGGER.search(text):  # most scripts: nothing to read line by line
        return ""
    text = re.sub(r"(?s)(\"\"\"|''').*?\1|@([\"']).*?\2@|<#.*?#>", "''", text)
    lines = dict.fromkeys(text.count("\n", 0, m.start()) for m in TRIGGER.finditer(text))
    all_lines = text.split("\n")
    for n in lines:
        s = all_lines[n].strip()
        if not s or s.startswith(("#", "//", "REM ", "rem ")):
            continue
        for pattern, unattended in CMDLETS + CLI:
            for m in re.finditer(pattern, s, re.I):
                if (not _quoted(s, m.start(), is_ps) and _command(s, m.start())
                        and not (unattended and re.search(unattended, s, re.I))):
                    return m.group(0)
        for pattern in CALLS:
            for m in re.finditer(pattern, s):
                if not _quoted(s, m.start(), is_ps):
                    return m.group(0).rstrip("( ")
        page = re.search(PAGES, s, re.I)
        if page and any(not _quoted(s, m.start(), is_ps) for m in re.finditer(OPENERS, s, re.I)):
            return page.group(0)
    return ""


class Shell:
    """Reads a shell command the way the shell runs it, enough to tell what runs from what is only data."""

    def __init__(self, cwd, depth=0, env=None):
        self.vars = dict(env or {"HOME": os.path.expanduser("~")})
        self.cwd, self.depth = cwd, depth
        self._segments = []
        self._heredocs = {}
        self._written_scripts = {}
        self.cleared_heredocs = set()
        self.cleared_words = set()

    def expand(self, word):
        word = re.sub(r"\$\{(\w+)\}|\$(\w+)", lambda m: self.vars.get(m.group(1) or m.group(2), os.environ.get(
            m.group(1) or m.group(2), m.group(0))), word)
        return os.path.expanduser(word)

    def script(self, word):
        """The text of the script file a word names, or None."""
        path = self.expand(word)
        path = path if os.path.isabs(path) else os.path.join(self.cwd, path)
        if path in self._written_scripts:
            return self._written_scripts[path]
        try:
            if os.path.isfile(path) and os.path.getsize(path) <= MAX_SCRIPT:
                with open(path, "rb") as f:
                    data = f.read()
                return None if b"\0" in data[:4096] else data.decode("utf-8", "replace")  # a program, not a script
        except OSError:
            pass
        return None

    def split(self, command):
        """(segments, heredocs): the simple commands, each a list of words, and the heredoc / PowerShell here-string
        bodies, keyed by the placeholder word that stands for each in its command. Raises ValueError on an open quote."""
        heredocs, out, pending = {}, [], []
        lines = command.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        i = 0
        while i < len(lines):
            line = lines[i]
            if pending:
                delim, strip, body = pending[0]
                if (line.strip() if strip else line) == delim:
                    pending.pop(0)
                else:
                    body.append(line)
                i += 1
                continue

            # PowerShell here-strings: @' ... '@ or @" ... "@ (closing delimiter must start at column 0).
            m_pw = re.search(r"@(['\"])\s*$", line)
            if m_pw:
                qch = m_pw.group(1)
                close_tok = qch + "@"
                key = f"__HEREDOC_{len(heredocs)}__"
                body = []
                prefix = line[:m_pw.start()]
                suffix = ""
                i += 1
                closed = False
                while i < len(lines):
                    cur = lines[i]
                    if cur.startswith(close_tok) and (len(cur) == 2 or cur[2].isspace() or cur[2] in "|;&>)"):
                        suffix = cur[2:]
                        closed = True
                        i += 1
                        break
                    body.append(cur)
                    i += 1
                if not closed:
                    raise ValueError("unterminated PowerShell here-string")
                heredocs[key] = body
                out.append(f"{prefix} {key} {suffix}".strip())
                continue

            def mark(m):
                key = f"__HEREDOC_{len(heredocs)}__"
                heredocs[key] = []
                pending.append((m.group(3), bool(m.group(1)), heredocs[key]))
                return " " + key
            out.append(re.sub(r"<<(-?)\s*(['\"]?)([A-Za-z_][\w.-]*)\2", mark, line))
            i += 1
        text = "\n".join(out)
        # Double backslashes inside unquoted Windows-style drive paths before POSIX shlex tokenizing.
        if "\\" in text:
            text = re.sub(r'(?<![\\"\'])([A-Za-z]:\\[^\s;|&()\'"]+)', lambda m: m.group(1).replace("\\", "\\\\"), text)
        lex = shlex.shlex(text, posix=True, punctuation_chars="();|&\n")
        lex.whitespace, lex.commenters = " \t\r", ""
        lex.wordchars += "$:{}[]@%+,=^!~/.-*?#\\"
        segments, cur = [], []
        for tok in lex:
            if tok and set(tok) <= set("();|&\n"):
                if cur:
                    segments.append((cur, tok))
                cur = []
            else:
                cur.append(tok)
        if cur:
            segments.append((cur, ""))
        return segments, {k: "\n".join(v) for k, v in heredocs.items()}

    def runs(self, command):
        """The sign-in a shell command runs, or ""."""
        segments, heredocs = self.split(command)
        self._segments = segments
        self._heredocs = heredocs
        piped_bodies = []
        for seg_idx, (words, sep) in enumerate(segments):
            # A PowerShell here-string (or echo/Write-Output of one) piped into a downstream interpreter:
            if sep == "|":
                seg_bodies = [(w, heredocs[w]) for w in words if w in heredocs]
                non_hd = [w for w in words if w not in heredocs]
                if seg_bodies and (not non_hd or non_hd[0].lower() in ("echo", "write-output", "printf")):
                    piped_bodies.extend(seg_bodies)
                    continue
            hit = self.segment(words, heredocs, extra_bodies=piped_bodies, seg_idx=seg_idx)
            piped_bodies = []
            if hit:
                return hit
        return ""

    def mention_surface(self, raw_cmd):
        """Portion of raw_cmd NOT already verified clean by scan_code(): non-interpreter commands (grep/echo/cat
        heredocs) still get mention-checked, while inline Python/PowerShell heredocs or -c scripts whose strings or
        comments merely mention sign-in tokens are not falsely denied (parity with script files)."""
        if not self.cleared_heredocs and not self.cleared_words:
            return raw_cmd
        parts = []
        for seg_idx, (words, _sep) in enumerate(self._segments):
            kept = []
            for w_idx, w in enumerate(words):
                if (seg_idx, w_idx) in self.cleared_words:
                    continue
                if w in self._heredocs:
                    if w in self.cleared_heredocs:
                        continue
                    kept.append(self._heredocs[w])
                else:
                    kept.append(w)
            if kept:
                parts.append(" ".join(kept))
        return "\n".join(parts)

    def segment(self, words, heredocs, extra_bodies=None, seg_idx=0):
        indexed = list(enumerate(words))
        i, wrapped = 0, False
        while i < len(indexed):  # leading assignments and wrappers: `S=/x; sudo -E timeout 60 az login`
            w = indexed[i][1]
            if re.fullmatch(r"[A-Za-z_]\w*=.*", w):
                name, value = w.split("=", 1)
                self.vars[name] = self.expand(value)
            elif w in WRAPPERS:
                wrapped = True
            elif not (wrapped and re.fullmatch(r"-\S*|\d+(\.\d+)?[smhd]?", w)):
                break
            i += 1
        indexed = indexed[i:]
        base = re.split(r"[/\\]", self.expand(indexed[0][1]))[-1] if indexed else ""
        if base in RUNNERS and len(indexed) > 1:  # uv run python x.py, npx -y wrangler login, pnpm dlx wrangler login
            if indexed[1][1] in RUNNERS[base]:
                indexed = indexed[2:]
            elif base in ("npx", "bunx"):
                indexed = indexed[1:]
            while indexed and indexed[0][1].startswith("-"):
                indexed = indexed[1:]
            base = re.split(r"[/\\]", self.expand(indexed[0][1]))[-1] if indexed else ""
        if not indexed or base.lower() in DATA:
            # cat/tee writing a .py/.ps1 heredoc that passes scan_code() (only quoted strings/comments,
            # zero executable sign-in calls) should not falsely trigger the raw MENTIONS fallback.
            if indexed and base.lower() in ("cat", "tee"):
                bodies = [(w, heredocs[w]) for _, w in indexed if w in heredocs] + list(extra_bodies or [])
                if bodies:
                    target = ""
                    for _, w in indexed[1:]:
                        if w in heredocs or w in (">", ">>", "1>", "1>>") or w.startswith("-"):
                            continue
                        cand = w.lstrip(">")
                        if cand.lower().endswith((".py", ".ps1", ".psm1")):
                            target = cand
                            break
                    if target:
                        tpath = self.expand(target)
                        tpath = tpath if os.path.isabs(tpath) else os.path.join(self.cwd, tpath)
                        is_ps = target.lower().endswith((".ps1", ".psm1"))
                        for key, body in bodies:
                            self._written_scripts[tpath] = body
                            if not scan_code(body, is_ps=is_ps):
                                self.cleared_heredocs.add(key)
            return ""
        words_only = [w for _, w in indexed]
        line = " ".join(self.expand(w) for w in words_only)
        for pattern, unattended in CMDLETS + CLI:
            m = re.match(r"(\S*[/\\])?" + pattern, line, re.I)
            if m and not (unattended and re.search(unattended, line, re.I)):
                return re.sub(r"^\S*[/\\]", "", m.group(0))
        page = next((m for m in (re.search(PAGES, w, re.I) for w in words_only[1:]) if m), None)
        if page and base.lower() in ("open", "xdg-open", "start-process", "start", "saps"):
            return page.group(0)
        kind = re.sub(r"[\d.]+$", "", re.sub(r"\.exe$", "", base.lower()))
        bodies = [(w, heredocs[w]) for _, w in indexed if w in heredocs] + list(extra_bodies or [])
        args = [(w_idx, w) for w_idx, w in indexed[1:] if w not in heredocs]
        if kind == "eval":
            return self.nested(" ".join(w for _, w in args))
        if kind in INTERPRETERS:
            return self.interpreter(kind, args, bodies, seg_idx=seg_idx)
        if base.lower().endswith(SCRIPT_EXT) or "/" in words_only[0] or "\\" in words_only[0]:
            text = self.script(words_only[0])
            if text is not None:
                return self.file(base, text, [w for _, w in args])
        return ""

    def interpreter(self, kind, args, bodies, seg_idx=0):
        is_ps = kind in ("pwsh", "powershell")
        raw_args = [w for _, w in args]
        for n, (w_idx, a) in enumerate(args):
            code = a in ("-c", "-e", "-Command", "-command", "--command", "--eval", "-p") or (
                kind in SHELLS and re.fullmatch(r"-[a-z]*c[a-z]*", a))
            if code and n + 1 < len(args):
                src_idx, src = args[n + 1]
                hit = self.nested(src) if kind in SHELLS else scan_code(src, is_ps=is_ps)
                if not hit and kind not in SHELLS:
                    self.cleared_words.add((seg_idx, src_idx))
                return hit
            if a.lower() == "-file" and n + 1 < len(args):
                text = self.script(raw_args[n + 1])
                return self.file(os.path.basename(raw_args[n + 1]), text, raw_args[n + 2:]) if text is not None else ""
            if a == "-m":
                return ""
            if a.startswith("-") and a != "-":
                continue
            if a != "-":
                name = os.path.basename(self.expand(a))
                text = self.script(a)
                if text is not None:
                    return self.file(name, text, raw_args[n + 1:])
            break  # the code comes from stdin: a heredoc or a pipe
        for key, body in bodies:
            hit = self.nested(body) if kind in SHELLS else scan_code(body, is_ps=is_ps)
            if hit:
                return hit
            if kind not in SHELLS:
                self.cleared_heredocs.add(key)
        return ""

    def file(self, name, text, args):
        """The sign-in a script file runs."""
        if re.fullmatch(r"test_\w+\.py|\w+_test\.py", name):  # unit tests call sign-in code with mocks
            return ""
        key = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
        if key in SCANNED:  # read before: a large script such as routerctl.py is read once, not on every call
            return SCANNED[key]
        if name.endswith((".sh", ".bash", ".zsh", ".command")) or re.match(r"#!.*\b(ba|z|k|da)?sh\b", text):
            hit = self.nested(text)
        else:
            hit = scan_code(text, is_ps=name.lower().endswith((".ps1", ".psm1")))
        hit = f"{hit} in {name}" if hit else ""
        SCANNED[key] = hit
        return hit

    def nested(self, command):
        if self.depth >= 3:
            return ""
        try:
            return Shell(self.cwd, self.depth + 1, self.vars).runs(command)
        except ValueError:
            return scan_code(command)


def _mcp_server(tool, args):
    """Extract the MCP server name from an agy or Claude MCP tool call, or ''."""
    if tool in ("call_mcp_tool", "mcp_tool") and isinstance(args, dict):
        return str(args.get("ServerName") or args.get("server_name") or args.get("server") or "")
    m = re.match(r"^mcp__([^_]+(?:[-_][^_]+)*?)__", tool)
    if m:
        return m.group(1)
    m = re.match(r"^mcp_(firefox[-_]devtools|chrome[-_]devtools)(?:_|$)", tool, re.I)
    if m:
        return m.group(1)
    return ""


def looks_like_signin(tool, args, cwd=""):
    """(what, runs): the sign-in the call opens, and True when it runs one. runs False means the call only mentions
    a sign-in: held once, then let through when sent again unchanged."""
    text = json.dumps(args) if not isinstance(args, str) else args
    if tool in ("Bash", "PowerShell", "run_command"):
        cmd = str(args.get("CommandLine") or args.get("command") or "") if isinstance(args, dict) else text
        shell = Shell(cwd or os.getcwd())
        mention_cmd = cmd
        try:
            hit = shell.runs(cmd)
            if not hit and tool == "PowerShell":
                hit = scan_code(cmd, is_ps=True)
            if not hit:
                mention_cmd = shell.mention_surface(cmd)
        except ValueError:  # a quote the reader could not close: read it as code
            hit = scan_code(cmd, is_ps=(tool == "PowerShell"))
        if hit:
            return hit, True
        for pattern, unattended in MENTIONS:
            m = re.search(pattern, mention_cmd, re.I)
            if m and not (unattended and re.search(unattended, mention_cmd, re.I)):
                return m.group(0), False
        return "", False
    m = re.search(PAGES, text, re.I)  # a browser tool opening a sign-in page
    if m:
        return m.group(0), True
    server = _mcp_server(tool, args)
    if server and UNAUTH_BROWSER_MCP.match(server):
        pm = re.search(PROTECTED_PORTALS, text, re.I)
        if pm:
            return f"{server} -> {pm.group(0)} (unauthenticated browser profile)", True
    return "", False


def _allow(is_agy):
    if is_agy:
        print(json.dumps({"decision": "allow"}))


def _deny(is_agy, reason):
    if is_agy:
        print(json.dumps({"decision": "deny", "reason": reason}))
    else:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))


def main():
    data = json.load(sys.stdin)
    is_agy = isinstance(data.get("toolCall"), dict)
    worker = os.environ.get("ROUTER_WORKER")
    if not worker:
        _allow(is_agy)
        return
    if is_agy:
        tc = data["toolCall"]
        tool, args = tc.get("name", ""), tc.get("args") or {}
    else:
        tool, args = data.get("tool_name", ""), data.get("tool_input") or {}
    try:
        with open(SCANNED_PATH, encoding="utf-8") as f:
            SCANNED.update(json.load(f))
    except (OSError, ValueError):
        pass
    known = len(SCANNED)
    what, runs = looks_like_signin(tool, args, data.get("cwd") or "")
    if len(SCANNED) != known:
        os.makedirs(SIGNIN, exist_ok=True)
        tmp = f"{SCANNED_PATH}.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(list(SCANNED.items())[-500:]), f)
        os.replace(tmp, SCANNED_PATH)
    if not what:
        _allow(is_agy)
        return
    now = time.time()
    try:
        if now - os.path.getmtime(os.path.join(SIGNIN, f"{worker}.ok")) < SIGNIN_FRESH:
            _allow(is_agy)
            return
    except OSError:
        pass
    routerctl = os.path.join(HOME, "bin", "routerctl.py")
    py_cmd = "python3"
    first = (f"{py_cmd} {routerctl} signin --worker {worker} --task <task number> --site \"<service or site>\" "
             f"--account \"<account to use>\" --why \"<what it is needed for>\" (add --url <sign-in URL>, --code "
             f"<device code>, or --browser <Browser> when applicable). It tells the operator which task, site, and "
             f"account the sign-in is for before it appears.")
    if runs:
        if "(unauthenticated browser profile)" in what:
            reason = (f"Held back: this call opens a protected portal in an unauthenticated browser MCP ({what}), "
                      f"which redirects to an unexplained sign-in window. Use a signed-in browser profile instead "
                      f"(never `firefox-devtools` or `chrome-devtools` for authenticated portals), or run this first "
                      f"if an interactive sign-in is required: {first} Sending this call again without `signin` does "
                      f"not let it through.")
        else:
            reason = (f"Held back: this call runs a sign-in ({what}), and you have not told the operator about it. Run "
                      f"this first, then this call again: {first} Sending this call again without `signin` does not let "
                      f"it through.")
    else:
        key = hashlib.sha256(f"{tool}\n{json.dumps(args, sort_keys=True)}".encode()).hexdigest()
        held_path = os.path.join(SIGNIN, f"{worker}.held.json")
        try:
            with open(held_path, encoding="utf-8") as f:
                held = {k: t for k, t in json.load(f).items() if now - t < RETRY_PASS}
        except (OSError, ValueError):
            held = {}
        if key in held:
            _allow(is_agy)
            return  # sent again unchanged: it only mentions a sign-in
        held[key] = now
        os.makedirs(SIGNIN, exist_ok=True)
        with open(held_path, "w", encoding="utf-8") as f:
            json.dump(held, f)
        reason = (f"Held back: this mentions a sign-in ({what}). If it opens one, run this first, then this call "
                  f"again: {first} If it only mentions a sign-in (a search, an echo, a file it writes), send it again "
                  f"unchanged and it goes through.")
    _deny(is_agy, reason)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        pass
