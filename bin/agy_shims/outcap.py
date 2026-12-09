#!/usr/bin/env python3
"""Worker-only stdout byte-capper with mode-0600 overflow spill.
Caps stdin to N UTF-8 bytes (default 6000, well under agy's ~10 KB run_command
truncation limit), drains remaining stdin to EOF so upstream scripts never hit
BrokenPipeError/SIGPIPE, preserves valid UTF-8 boundaries, and appends one
compact omission footer only when bytes were omitted. When bytes are omitted
and ROUTER_RUN_DIR is a writable directory (unless --no-spill or
ROUTER_OUTCAP_SPILL=0), spills the full output (up to 2 MB, mode 0600) to
$ROUTER_RUN_DIR/oc-<pid>.txt so the worker can inspect it in one read_file call
instead of re-running serial re-slice scripts. Stdlib-only (-I -S safe).
"""
import errno
import os
import sys

DEFAULT_BYTES = 6000
MIN_BYTES = 64
MAX_SPILL_BYTES = 2 * 1024 * 1024  # 2 MB cap per spill file


def parse_args(argv):
    env_val = os.environ.get("ROUTER_OUTCAP_BYTES", "").strip()
    limit = DEFAULT_BYTES
    if env_val:
        try:
            limit = int(env_val)
        except ValueError:
            pass
    spill = os.environ.get("ROUTER_OUTCAP_SPILL", "1").strip() != "0"
    args = argv[1:]
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--no-spill":
            spill = False
            i += 1
            continue
        if a in ("-c", "--bytes") and i + 1 < len(args):
            try:
                limit = int(args[i + 1])
            except ValueError:
                pass
            i += 2
            continue
        if a.startswith("-c") and a[2:].isdigit():
            limit = int(a[2:])
        elif a.startswith("--bytes=") and a[8:].isdigit():
            limit = int(a[8:])
        elif a.isdigit():
            limit = int(a)
        i += 1
    return max(MIN_BYTES, limit), spill


def parse_limit(argv):
    return parse_args(argv)[0]


def _open_spill(run_dir):
    """Create a unique mode-0600 spill file inside run_dir, or return (None, None)."""
    if not run_dir or not os.path.isdir(run_dir):
        return None, None
    pid = os.getpid()
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    for seq in range(100):
        name = f"oc-{pid}.txt" if seq == 0 else f"oc-{pid}-{seq}.txt"
        path = os.path.join(run_dir, name)
        try:
            fd = os.open(path, flags, 0o600)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
            return fd, path
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                continue
            return None, None
    return None, None


def trim_utf8_tail(data):
    """Trim an incomplete trailing UTF-8 multibyte sequence so output stays valid UTF-8."""
    n = len(data)
    if n == 0:
        return data
    # Walk back at most 3 continuation bytes (0b10xxxxxx) to find a possible lead byte
    i = n - 1
    while i >= max(0, n - 4) and (data[i] & 0xC0) == 0x80:
        i -= 1
    if i < 0:
        return data
    lead = data[i]
    if lead < 0x80:
        return data
    if (lead & 0xE0) == 0xC0:
        need = 2
    elif (lead & 0xF0) == 0xE0:
        need = 3
    elif (lead & 0xF8) == 0xF0:
        need = 4
    else:
        return data[:i]
    return data if (n - i) >= need else data[:i]


def main():
    limit, allow_spill = parse_args(sys.argv)
    run_dir = os.environ.get("ROUTER_RUN_DIR", "").strip() if allow_spill else ""
    stdin = sys.stdin.buffer
    stdout = sys.stdout.buffer
    kept = bytearray()
    omitted = 0
    spill_fd = None
    spill_path = None
    spill_written = 0
    spill_capped = False

    def _write_spill(buf):
        nonlocal spill_written, spill_capped, spill_fd
        if spill_fd is None or spill_capped or not buf:
            return
        room = MAX_SPILL_BYTES - spill_written
        if room <= 0:
            spill_capped = True
            return
        part = buf[:room]
        try:
            os.write(spill_fd, part)
            spill_written += len(part)
            if len(buf) > room:
                spill_capped = True
        except OSError:
            try:
                os.close(spill_fd)
            except OSError:
                pass
            spill_fd = None

    try:
        while True:
            chunk = stdin.read(65536)
            if not chunk:
                break
            rem = limit - len(kept)
            if rem > 0:
                if len(chunk) <= rem:
                    kept.extend(chunk)
                else:
                    kept.extend(chunk[:rem])
                    extra = chunk[rem:]
                    omitted += len(extra)
                    if allow_spill and run_dir and spill_fd is None and spill_path is None:
                        spill_fd, spill_path = _open_spill(run_dir)
                        if spill_fd is not None:
                            _write_spill(bytes(kept))
                            _write_spill(extra)
            else:
                omitted += len(chunk)
                if allow_spill and run_dir and spill_fd is None and spill_path is None:
                    spill_fd, spill_path = _open_spill(run_dir)
                    if spill_fd is not None:
                        _write_spill(bytes(kept))
                _write_spill(chunk)
    except KeyboardInterrupt:
        pass
    finally:
        if spill_fd is not None:
            try:
                os.close(spill_fd)
            except OSError:
                pass
    try:
        if omitted > 0:
            raw = trim_utf8_tail(bytes(kept))
            omitted += len(kept) - len(raw)
            stdout.write(raw)
            sep = "" if raw.endswith(b"\n") else "\n"
            footer = f"{sep}...[outcap: capped at {limit} bytes; {omitted} bytes omitted]\n"
            if spill_path and spill_written > 0:
                note = "first 2MB; read_file" if spill_capped else "read_file"
                footer += f"Full: {spill_path} ({note})\n"
            stdout.write(footer.encode("utf-8", errors="replace"))
        else:
            stdout.write(bytes(kept))
        stdout.flush()
    except BrokenPipeError:
        pass


if __name__ == "__main__":
    main()
