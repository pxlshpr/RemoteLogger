#!/usr/bin/env python3
"""
Unified Remote Log Server for iOS apps.
Receives structured JSON logs from any app, routes to per-app log files,
and displays color-coded output in the terminal.

Listens on all interfaces at port 9876 for POST /log requests.

Run:
    python3 log_server.py
    python3 log_server.py --log-dir /tmp/remote-logs
"""

import argparse
import errno
import json
import os
import re
import resource
import sys
import time
from collections import OrderedDict
from datetime import datetime
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from threading import Lock
from pathlib import Path

PORT = 9876

# Default log directory — per-app subdirectories created automatically
DEFAULT_LOG_DIR = os.path.expanduser("~/Developer/.remote-logs")

# ANSI colors
COLORS = {
    "debug":    "\033[90m",    # gray
    "info":     "\033[36m",    # cyan
    "warning":  "\033[33m",    # yellow
    "error":    "\033[31m",    # red
    "critical": "\033[1;31m",  # bold red
}
RESET = "\033[0m"
BOLD = "\033[1m"
DIM = "\033[2m"

# App colors for the [AppName] prefix
APP_COLORS = {
    "NutriKit":   "\033[1;32m",  # bold green
    "KanbanSync": "\033[1;34m",  # bold blue
    "Spare":      "\033[1;33m",  # bold yellow
}
DEFAULT_APP_COLOR = "\033[1;37m"  # bold white

# Category colors for visual grouping
CAT_COLORS = {
    "sync-pull":      "\033[35m",   # magenta
    "sync-push":      "\033[34m",   # blue
    "ui-refresh":     "\033[32m",   # green
    "data-fetch":     "\033[36m",   # cyan
    "notification":   "\033[33m",   # yellow
    "calorie-target": "\033[1;35m", # bold magenta
    "github":         "\033[1;34m", # bold blue
    "ssh":            "\033[1;36m", # bold cyan
    "parser":         "\033[32m",   # green
}


class OpenFiles:
    """The files being written to, the last few used kept open.

    A Mac lets a program from launchd have 256 files open. There is one here for each branch of each device, for ever:
    the 257th could not be opened, nor any after it, and from September to December 2026 every new branch's lines only
    reached stdout. So only the last `most` stay open. One that was closed, thrown away or put in another's place is
    opened again when its next line comes. Callers hold `LogHandler._file_lock`."""

    def __init__(self, most=64):
        self.most = most
        self._open = OrderedDict()  # path -> file handle, the one used longest ago first
        self._told = {}             # what went wrong -> when it was last said

    def write(self, path, text):
        try:
            fh = self._handle(path)
            fh.write(text)
            fh.flush()
        except OSError as e:
            self.close(path)
            self.tell(f"Cannot write {path}: {e}", kind=(e.errno, path if e.errno != errno.ENOSPC else ""))

    def _handle(self, path):
        fh = self._open.get(path)
        if fh is not None:
            try:
                there, ours = os.stat(path), os.fstat(fh.fileno())
                if (there.st_ino, there.st_dev) == (ours.st_ino, ours.st_dev):
                    self._open.move_to_end(path)
                    return fh
            except FileNotFoundError:
                pass
            self.close(path)
        while len(self._open) >= self.most:
            self.close(next(iter(self._open)))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fh = self._open[path] = open(path, "a", encoding="utf-8", errors="replace")
        return fh

    def close(self, path):
        fh = self._open.pop(path, None)
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass  # a full disk refuses the last bytes again

    def close_all(self):
        for path in list(self._open):
            self.close(path)

    def tell(self, words, kind):
        """Says that something is wrong, once a minute at most for each kind: a full disk is one line, not one per line."""
        now = time.time()
        if now - self._told.get(kind, 0) >= 60:
            self._told[kind] = now
            print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  [ERROR] {words}", flush=True)


def last_lines(path, count):
    """The last `count` lines of a file, read from its end: some of these are hundreds of megabytes."""
    if count <= 0:
        return b""
    with open(path, "rb") as f:
        at = f.seek(0, os.SEEK_END)
        kept = b""
        while at > 0 and kept.count(b"\n") <= count:
            step = min(1 << 16, at)
            at -= step
            f.seek(at)
            kept = f.read(step) + kept
    return b"".join(kept.splitlines(keepends=True)[-count:])


class LogHandler(BaseHTTPRequestHandler):
    log_dir = DEFAULT_LOG_DIR
    files = OpenFiles()
    # Each line is shown as it comes when somebody is watching (a terminal). Under launchd it isn't: stdout is a file then,
    # and a second copy of everything made it 1.7 GB. `--echo` shows them anyway.
    echo = False
    # Guard concurrent writes / handle creation now that the server runs each
    # request on its own thread (ThreadingHTTPServer). Without this, two
    # threads can race on the file-handle dict or interleave bytes inside a
    # single log line.
    _file_lock = Lock()
    _print_lock = Lock()

    def do_POST(self):
        if self.path.startswith("/log"):
            length = int(self.headers.get("Content-Length", 0))
            body = self.rfile.read(length)
            try:
                entry = json.loads(body)
                self._handle_log(entry)
            except json.JSONDecodeError:
                if self.echo:
                    print(f"  [RAW] {body.decode('utf-8', errors='replace')}")
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")
        else:
            self.send_response(404)
            self.end_headers()

    def do_GET(self):
        if self.path == "/ping":
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"pong")
        elif self.path.startswith("/logs/"):
            self._serve_logs()
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):
        pass  # suppress default HTTP logging

    @staticmethod
    def _field(entry, key, default):
        """Read a routing field (device/branch) — top-level wins, then `extra`, then the default.
        Blank/whitespace values fall back to the default so missing fields never produce an empty
        path segment."""
        val = entry.get(key)
        if val is None:
            val = (entry.get("extra") or {}).get(key)
        val = str(val).strip() if val is not None else ""
        return val or default

    @staticmethod
    def _safe(segment):
        """Restrict a path segment to filename-safe characters (the device id / branch tag come
        from the client, so don't let them escape the log dir or break the bracket naming)."""
        return re.sub(r"[^A-Za-z0-9._-]", "_", segment)

    def _split_filename(self, app, device, branch):
        """Per-device + per-branch log filename: `[app][device][branch].log` — so one task's logs on
        one device are trivially isolatable from concurrent work on other branches/devices."""
        return f"[{self._safe(app)}][{self._safe(device)}][{self._safe(branch)}].log"

    def _handle_log(self, entry):
        app = entry.get("app", "NutriKit")
        device = self._field(entry, "device", "unknown")
        branch = self._field(entry, "branch", "main")
        if self.echo:
            self._print_log(entry, app, device, branch)
        self._write_to_file(entry, app, device, branch)

    def _print_log(self, entry, app, device, branch):
        ts = entry.get("timestamp", "")
        level = entry.get("level", "info").lower()
        category = entry.get("category", "")
        message = entry.get("message", "")
        extra = entry.get("extra", {})

        color = COLORS.get(level, "")
        cat_color = CAT_COLORS.get(category, DIM)
        app_color = APP_COLORS.get(app, DEFAULT_APP_COLOR)

        # Format timestamp
        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            time_str = dt.strftime("%H:%M:%S.%f")[:-3]
        except (ValueError, AttributeError):
            time_str = ts[:12] if ts else "??:??:??"

        level_tag = level.upper().ljust(5)
        cat_tag = f"[{category}]" if category else ""
        app_tag = f"[{app}]".ljust(13)
        # Only surface the device/branch segment when the client actually sent one, so legacy apps
        # that don't (KanbanSync, Spare, older builds) keep their clean single-column output.
        id_seg = ""
        if device != "unknown" or branch != "main":
            id_seg = f"{DIM}[{device}/{branch}]{RESET} "

        line = (
            f"{DIM}{time_str}{RESET} "
            f"{app_color}{app_tag}{RESET} "
            f"{id_seg}"
            f"{color}{level_tag}{RESET} "
            f"{cat_color}{cat_tag}{RESET} "
            f"{message}"
        )
        if extra:
            pairs = " ".join(f"{k}={v}" for k, v in extra.items())
            line = f"{line}  {DIM}{pairs}{RESET}"

        # Hold the lock across the print + flush so threads don't interleave
        # halves of one log line in the terminal.
        with self._print_lock:
            print(line)
            sys.stdout.flush()

    def _write_to_file(self, entry, app, device, branch):
        """Write a plain-text log line to BOTH the per-device/per-branch split file
        (`<app>/[app][device][branch].log`) and the legacy combined `<app>/remote-logs.txt`.

        The split file is the #2011 isolation feature (one task on one device, on its own). The
        combined file is kept for backward compatibility — the `search-logs`/stress-test flows and
        existing muscle memory still read `<app>/remote-logs.txt`."""
        ts = entry.get("timestamp", "")
        level = entry.get("level", "info").upper().ljust(5)
        category = entry.get("category", "")
        message = entry.get("message", "")
        extra = entry.get("extra", {})

        try:
            dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
            time_str = dt.strftime("%H:%M:%S.%f")[:-3]
            day_str = dt.strftime("%Y-%m-%d")
        except (ValueError, AttributeError):
            time_str = ts[:12] if ts else "??:??:??"
            day_str = ""

        cat_tag = f"[{category}] " if category else ""
        extra_str = ""
        if extra:
            extra_str = "  " + " ".join(f"{k}={v}" for k, v in extra.items())

        line = f"{time_str} {level} {cat_tag}{message}{extra_str}\n"
        app_dir = os.path.join(self.log_dir, self._safe(app))
        combined_path = os.path.join(app_dir, "remote-logs.txt")
        split_path = os.path.join(app_dir, self._split_filename(app, device, branch))

        targets = [(split_path, line), (combined_path, line)]

        # NutriKit #2055: every CloudKit-related line (category `ck-*`) ALSO lands in one
        # persistent aggregate at the log ROOT — outside every app dir, so branch-scoped
        # flushes (/flushlogs) never clear it. All apps/devices/branches converge here
        # (that's the point: long-term evidence of residue cleanups + cache regrowth
        # across every install), so each line carries its origin and a full date.
        # NutriKit #2083: same for `restore-*` → restore.log — a restore-mode firing is
        # evidence of a real data-loss event on some device and must survive routine flushes.
        for prefix, aggregate in (("ck-", "cloudkit.log"), ("restore-", "restore.log")):
            if category.startswith(prefix):
                agg_line = (f"{day_str} {time_str} {level} "
                            f"[{self._safe(app)}/{device}/{branch}] {cat_tag}{message}{extra_str}\n")
                targets.append((os.path.join(self.log_dir, aggregate), agg_line))

        # One write+flush per line under the lock so concurrent requests
        # never interleave bytes inside a single log line.
        with self._file_lock:
            for path, out in targets:
                self.files.write(path, out)

    def _serve_logs(self):
        """GET /logs/<app>?lines=100 — serve recent log lines from the combined file.
        GET /logs/<app>?device=<d>&branch=<b>&lines=100 — serve a specific per-device/per-branch
        split file instead (both device and branch must be given to select a split)."""
        parts = self.path.split("/")
        if len(parts) < 3:
            self.send_response(400)
            self.end_headers()
            return

        app = parts[2].split("?")[0]

        # Parse query (?lines=N, ?device=, ?branch=)
        lines = 100
        device = None
        branch = None
        if "?" in self.path:
            query = self.path.split("?", 1)[1]
            for param in query.split("&"):
                if param.startswith("lines="):
                    try:
                        lines = int(param.split("=", 1)[1])
                    except ValueError:
                        pass
                elif param.startswith("device="):
                    device = param.split("=", 1)[1] or None
                elif param.startswith("branch="):
                    branch = param.split("=", 1)[1] or None

        # device+branch selects the split file; otherwise the combined file.
        if device is not None and branch is not None:
            filename = self._split_filename(app, device, branch)
        else:
            filename = "remote-logs.txt"
        log_path = os.path.join(self.log_dir, self._safe(app), filename)

        if not os.path.exists(log_path):
            self.send_response(404)
            self.end_headers()
            self.wfile.write(f"No logs at {filename} for {app}".encode())
            return

        tail = last_lines(log_path, lines)

        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(tail)


class LogServer(ThreadingHTTPServer):
    # Don't let a connected client block server shutdown forever.
    daemon_threads = True
    # Room for a sudden spike of connections (each iOS log is a TCP connection of its own, because RemoteLogger uses an
    # ephemeral URLSession): the default 5 refuses some. It has to be here, on the class: the listening starts as the server
    # is made, so setting it afterwards, as this did until December 2026, changes nothing.
    request_queue_size = 128

    def handle_error(self, request, client_address):
        """A phone that went away in the middle isn't an error worth twenty lines."""
        if not isinstance(sys.exc_info()[1], ConnectionError):
            super().handle_error(request, client_address)


def main():
    parser = argparse.ArgumentParser(description="Unified Remote Log Server")
    parser.add_argument("--port", type=int, default=PORT)
    parser.add_argument("--log-dir", default=DEFAULT_LOG_DIR,
                        help="Directory for per-app log files")
    parser.add_argument("--echo", action="store_true",
                        help="Show every line as it comes even when stdout is not a terminal")
    args = parser.parse_args()

    # Each phone's connection counts as an open file too, and launchd starts us with room for 256 in all.
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    try:
        resource.setrlimit(resource.RLIMIT_NOFILE, (min(2048, hard), hard))
    except (ValueError, OSError):
        pass

    LogHandler.log_dir = args.log_dir
    LogHandler.echo = args.echo or sys.stdout.isatty()
    os.makedirs(args.log_dir, exist_ok=True)

    # ThreadingHTTPServer spawns a thread per request so a burst of POSTs
    # from one app (e.g. picker open: viewDidLoad → viewDidAppear → multiple
    # viewDidLayoutSubviews → updateUIViewController in a few hundred ms)
    # doesn't overflow the OS socket backlog and silently drop connections.
    server = LogServer(("0.0.0.0", args.port), LogHandler)
    print(f"{BOLD}Unified Remote Log Server{RESET}")
    print(f"Listening on 0.0.0.0:{args.port}")
    print(f"Log directory: {args.log_dir}")
    print(f"Combined logs:  {args.log_dir}/<AppName>/remote-logs.txt")
    print(f"Per-dev/branch: {args.log_dir}/<AppName>/[<AppName>][<device>][<branch>].log")
    print(f"Read logs: GET /logs/<AppName>?lines=100  (add &device=<d>&branch=<b> for a split file)")
    print(f"{'─' * 60}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print(f"\n{DIM}Server stopped.{RESET}")
        LogHandler.files.close_all()
        server.server_close()


if __name__ == "__main__":
    main()
