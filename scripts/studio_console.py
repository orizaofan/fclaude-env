"""Authenticated browser terminal. Each connection owns only its tmux client."""
from __future__ import annotations

import base64
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import select
import signal
import struct
import subprocess
import termios
import threading
import time

ROOT = Path(__file__).resolve().parent
ASSETS = {
    "/console/prism.js": ("prism.js", "text/javascript"),
    "/console": ("console.html", "text/html"),
    "/console/app.js": ("console.js", "text/javascript"),
    "/console/style.css": ("console.css", "text/css"),
    "/console/xterm.js": ("vendor/xterm-5.5.0/xterm.js", "text/javascript"),
    "/console/xterm.css": ("vendor/xterm-5.5.0/xterm.css", "text/css"),
    "/console/fit.js": ("vendor/addon-fit-0.10.0/addon-fit.js", "text/javascript"),
}


def serve_asset(handler, path):
    filename, mime = ASSETS[path]
    body = (ROOT / filename).read_bytes()
    handler.send_response(200)
    handler.send_header("Content-Type", mime + "; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Referrer-Policy", "no-referrer")
    handler.send_header("Content-Security-Policy", "default-src 'none'; script-src 'self'; "
                        "style-src 'self' 'unsafe-inline'; connect-src 'self'; "
                        "img-src 'self' data: blob:; frame-ancestors 'none'; base-uri 'none'")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def winsize(data):
    cols, rows = data.get("cols"), data.get("rows")
    if type(cols) is not int or type(rows) is not int or not (20 <= cols <= 500 and 5 <= rows <= 200):
        raise ValueError("终端尺寸无效")
    return struct.pack("HHHH", rows, cols, 0, 0)


class Viewer:
    def __init__(self, dispatcher, size):
        self.lock = threading.Lock()
        self.closed = threading.Event()
        self.container = dispatcher.container
        self.session = "=" + dispatcher.tmux_session
        self.master, slave = os.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, size)
            os.set_blocking(self.master, False)
            # The browser cannot supply a command, a container or a session.
            # exec preserves the PID. Capture the container-side client identity
            # before forwarding any terminal bytes to or from the browser.
            self.proc = subprocess.Popen([
                "docker", "exec", "-it", self.container, "/usr/local/bin/enter-dev",
                "/bin/sh", "-c", 'printf "studio %s " "$$"; tty; '
                'export TERM=xterm-256color; exec tmux -u attach-session -t "$1"',
                "studio", self.session,
            ], stdin=slave, stdout=slave, stderr=slave, start_new_session=True)
            self.client = self._client_identity()
        except BaseException:
            os.close(self.master)
            if hasattr(self, "proc"):
                self.proc.kill()
                self.proc.wait()
            raise
        finally:
            os.close(slave)

    def _client_identity(self):
        deadline = time.monotonic() + 8
        line = bytearray()
        while len(line) < 96 and select.select([self.master], [], [], max(0, deadline-time.monotonic()))[0]:
            byte = os.read(self.master, 1)
            if not byte or byte == b"\n":
                break
            line.extend(byte)
        match = re.fullmatch(rb"studio ([1-9][0-9]*) (/dev/pts/[0-9]+)\r*", line)
        if not match:
            raise ValueError("未能确认沙箱终端身份")
        return match[1].decode(), match[2].decode()

    def _detach_client(self):
        # Killing the local docker CLI alone leaves an orphaned interactive
        # client. Never detach a whole session, or a client using a recycled tty.
        pid, tty = self.client
        tmux = ["docker", "exec", self.container, "/usr/local/bin/enter-dev", "tmux"]
        for _ in range(3):
            clients = subprocess.run(
                tmux + ["list-clients", "-t", self.session, "-F", "#{client_pid} #{client_name}"],
                text=True, capture_output=True, timeout=4,
            )
            if f"{pid} {tty}" in clients.stdout.splitlines():
                result = subprocess.run(tmux + ["detach-client", "-t", tty], capture_output=True, timeout=4)
                if result.returncode == 0:
                    return
            if self.proc.poll() is not None:
                return
            time.sleep(0.08)

    def action(self, data):
        with self.lock:
            if self.closed.is_set() or self.proc.poll() is not None:
                raise ValueError("终端已断开")
            op = data.get("op")
            if op == "detach":
                self.closed.set()
            elif op == "resize":
                fcntl.ioctl(self.master, termios.TIOCSWINSZ, winsize(data))
                self.proc.send_signal(signal.SIGWINCH)
            elif op == "input":
                value = data.get("text")
                if not isinstance(value, str) or len(value) > 65536:
                    raise ValueError("请分段粘贴")
                view = memoryview(value.encode("utf-8"))
                while view:
                    if not select.select([], [self.master], [], 2)[1]:
                        raise ValueError("终端输入超时，请检查画面")
                    view = view[os.write(self.master, view):]
            else:
                raise ValueError("未知终端操作")

    def stream(self, handler, viewer_id, stop):
        handler.close_connection = True
        handler.connection.settimeout(10)
        handler.send_response(200)
        handler.send_header("Content-Type", "application/x-ndjson")
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Cache-Control", "no-store, no-transform")
        handler.send_header("X-Accel-Buffering", "no")
        handler.send_header("Connection", "close")
        handler.end_headers()

        def emit(**data):
            handler.wfile.write(json.dumps(data).encode("ascii") + b"\n")
            handler.wfile.flush()

        emit(id=viewer_id)
        while not self.closed.is_set() and not stop.is_set():
            ready, _, _ = select.select([self.master, handler.connection], [], [], 1)
            if handler.connection in ready:
                break
            if self.master in ready:
                chunk = os.read(self.master, 32768)
                if not chunk:
                    break
                emit(output=base64.b64encode(chunk).decode("ascii"))
            elif self.proc.poll() is not None:
                break
            else:
                emit()

    def close(self):
        with self.lock:
            self.closed.set()
            try:
                self._detach_client()
            except (OSError, subprocess.SubprocessError):
                pass
            os.close(self.master)
            if self.proc.poll() is None:
                self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()


class Console:
    def __init__(self):
        self.lock = threading.Lock()
        self.viewers = {}

    def handle(self, handler, runtime, data):
        if data.get("op") != "open":
            key = data.get("id")
            with self.lock:
                view = self.viewers.get(key) if isinstance(key, str) else None
            if view is None or view.session != "=" + runtime.dispatcher.tmux_session:
                if data.get("op") == "detach":
                    handler._send_json(200, {"ok": True})
                    return
                raise ValueError("连接已失效，请重新连接")
            try:
                view.action(data)
            except OSError:
                raise ValueError("连接已中断，未重发输入") from None
            handler._send_json(200, {"ok": True})
            return

        size = winsize(data)
        dispatcher = runtime.dispatcher
        state = dispatcher.container_state()
        if not state["running"] or state["paused"] or not dispatcher.tmux_attached():
            raise ValueError("沙箱或 tmux 会话未就绪")
        key = secrets.token_urlsafe(24)
        with self.lock:
            if len(self.viewers) >= 4:
                raise ValueError("控制台连接已满，请先断开其他窗口")
            try:
                view = Viewer(dispatcher, size)
            except OSError:
                raise ValueError("无法连接沙箱终端") from None
            self.viewers[key] = view
        try:
            view.stream(handler, key, runtime._stop)
        except OSError:
            pass  # browser closed or the PTY reached EOF
        finally:
            with self.lock:
                self.viewers.pop(key, None)
            view.close()
