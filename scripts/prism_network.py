"""Fail-closed egress for Prism standard containers, independent of the host network."""
import asyncio
import base64
import os
from pathlib import Path
import re
import ssl
import stat
import subprocess
import sys
import tempfile
import threading
import time
from urllib.parse import unquote, urlsplit

from prism_wire import SOCKET, TARGET, relay

ROOT = Path(__file__).resolve().parents[1] / ".runtime"
SECRET = ROOT / "upstream"
MESSAGES = {
    "missing": "未配置代理 · 已断网",
    "invalid": "代理配置无效 · 已断网",
    "unsafe": "未通过容器网络隔离检查",
    "blocked": "代理或目标 HTTPS 预检失败 · 已断网",
    "checking": "正在检查网络隔离和代理",
    "passed": "网络预检通过 · HTTPS 可用",
}


def parse(value):
    if value.startswith(("vless://", "ss://")):
        from prism_xray import outbound
        if re.search(r"[\x00-\x1f\x7f]", value):
            raise ValueError()
        outbound(value)
        return None
    if not value or not value.isascii() or not value.isprintable() or re.search(r"\s|\\|[?#]|%(?![0-9A-Fa-f]{2})", value):
        raise ValueError()
    u = urlsplit(value)
    if (u.scheme not in {"http", "https", "socks5", "socks5h"} or not u.hostname or not u.port
            or u.path not in ("", "/") or u.netloc.count("@") > 1
            or not re.fullmatch("[A-Za-z0-9.:-]+", u.hostname)):
        raise ValueError()
    user, password = [unquote(x or "", errors="strict").encode() for x in (u.username, u.password)]
    if (b":" in user or max(len(user), len(password)) > 255
            or ("@" in u.netloc and not (user and password))):
        raise ValueError()
    return u, user, password


def read_config():
    try:
        st = SECRET.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_mode & 0o077 or st.st_uid != os.getuid() or st.st_size > 4096:
            raise ValueError()
        value = SECRET.read_text()
        if value:
            parse(value)
        return value
    except FileNotFoundError:
        return ""


def configure(value):
    if (Path.home()/".config/prism/transit").is_dir():
        raise ValueError("managed transit")
    if value:
        parse(value)
    with tempfile.NamedTemporaryFile(mode="w", dir=ROOT, delete=False) as f:
        f.write(value)
    os.replace(f.name, SECRET)


async def negotiate(reader, writer, proxy, dest):
    u, user, password = proxy
    if u.scheme in ("http", "https"):
        message = f"CONNECT {dest}:443 HTTP/1.1\r\nHost: {dest}:443\r\n".encode()
        if user:
            message += b"Proxy-Authorization: Basic " + base64.b64encode(user + b":" + password) + b"\r\n"
        writer.write(message + b"\r\n")
        await writer.drain()
        response = await reader.readuntil(b"\r\n\r\n")
        if not re.match(rb"HTTP/1\.[01] 200[ \r]", response):
            raise ValueError()
        return
    # Send the destination hostname to the SOCKS server. No local destination DNS.
    def field(b):
        return bytes([len(b)]) + b
    method = b"\x02" if user else b"\0"
    writer.write(b"\x05\x01" + method)
    if await reader.readexactly(2) != b"\x05" + method:
        raise ValueError()
    if user:
        writer.write(b"\x01" + field(user) + field(password))
        if await reader.readexactly(2) != b"\x01\0":
            raise ValueError()
    writer.write(b"\x05\x01\0\x03" + field(dest.encode()) + b"\x01\xbb")
    if await reader.readexactly(3) != b"\x05\0\0":
        raise ValueError()
    kind = (await reader.readexactly(1))[0]
    length = (await reader.readexactly(1))[0] if kind == 3 else {1: 4, 4: 16}[kind]
    await reader.readexactly(length + 2)


class Gate:
    HEALTHY_INTERVAL = 60
    RETRY_INTERVAL = 3
    MAX_RETRY = 12

    def __init__(self, container="fclaude-sandbox"):
        from prism_xray import Client
        self.client = Client()
        self.container = container
        self.lock = threading.Lock()
        self.state = "checking"
        self.config = None
        self.checked = 0
        self.retry_interval = self.RETRY_INTERVAL
        self.recheck = threading.Event()
        self.directory = ROOT / "net"

    def start(self):
        self.directory.mkdir(exist_ok=True)
        self.directory.chmod(0o711)
        threading.Thread(target=asyncio.run, args=(self.serve(),), daemon=True).start()
        threading.Thread(target=self.monitor, daemon=True).start()

    async def serve(self):
        path = self.directory / SOCKET
        path.unlink(missing_ok=True)
        server = await asyncio.start_unix_server(self.handle, path=str(path), limit=16384)
        path.chmod(0o666)  # Parent .runtime remains 0700. Only the socket directory is mounted.
        async with server:
            await server.serve_forever()

    def current(self):
        try:
            return read_config()
        except (ValueError, OSError):
            return None

    def client_down(self, config):
        if not config or not config.startswith(("ss://", "vless://")):
            return False
        proc = self.client.proc
        return proc is None or proc.poll() is not None

    def due(self):
        config = self.current()
        if config != self.config or not self.checked:
            return True
        if not config:
            return False
        elapsed = time.monotonic() - self.checked
        if self.state != "passed":
            return elapsed >= self.retry_interval
        return (self.client_down(config) or elapsed >= self.HEALTHY_INTERVAL
                or (self.recheck.is_set() and elapsed >= self.RETRY_INTERVAL))

    def monitor(self):
        while True:
            if self.due():
                self.check()
            time.sleep(1)

    def check(self, force=False):
        with self.lock:
            config = self.current()
            changed = config != self.config
            down = self.client_down(config)
            if (not force and not changed and not (down and self.state == "passed")
                    and time.monotonic() - self.checked < self.RETRY_INTERVAL and self.checked):
                return self.state
            first_failure = changed or self.state in ("passed", "checking")
            if changed or down or self.state != "passed":
                self.state = "checking"
            self.recheck.clear()
            self.config = config
            result = "unsafe"
            try:
                self.client.prepare(config)
                p = subprocess.run(["docker", "exec", self.container, "/usr/bin/python3", "-IB",
                                    "/opt/prism_wire.py", "check" if config else "isolation"],
                                   capture_output=True, timeout=13)
                if p.returncode == 0 and p.stdout.strip() == b"isolated" and not config:
                    result = "missing" if config == "" else "invalid"
                elif p.returncode == 0 and config and p.stdout.strip() in (b"passed", b"blocked"):
                    result = p.stdout.strip().decode()
            except (OSError, ValueError, subprocess.TimeoutExpired):
                result = "blocked" if config else "unsafe"
            if result == "passed" and self.client_down(config):
                result = "blocked"
            self.retry_interval = (self.RETRY_INTERVAL if result == "passed" or first_failure
                                   else min(self.MAX_RETRY, 2 * self.retry_interval))
            self.checked = time.monotonic()
            self.state = result if config == self.current() else "checking"
            return self.state

    def require(self):
        state = self.check()
        if state != "passed":
            raise RuntimeError(MESSAGES[state] + "。请在服务器管理中设置代理并重试。")

    async def handle(self, reader, writer):
        upstream = task = None
        dialing = False
        try:
            request = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 6)
            match = re.fullmatch(rb"CONNECT ([A-Za-z0-9.-]{1,253}):443 HTTP/1\.[01]", request.split(b"\r\n", 1)[0])
            config = self.current()
            if not match or not config or config != self.config:
                return
            dest = match[1].decode().lower()
            if self.state != "passed" and not (dest == TARGET and self.lock.locked()):
                return
            proxy = parse(config)
            if proxy is None:
                if self.client.value != config or self.client.endpoint is None:
                    return
                proxy = self.client.endpoint
            u = proxy[0]
            tls = ssl.create_default_context() if u.scheme == "https" else None
            dialing = True
            remote, upstream = await asyncio.wait_for(
                asyncio.open_connection(u.hostname, u.port, ssl=tls, limit=16384), 5)
            await asyncio.wait_for(negotiate(remote, upstream, proxy, dest), 4)
            dialing = False
            if self.current() != config or (self.state != "passed" and not (dest == TARGET and self.lock.locked())):
                return
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            task = asyncio.create_task(relay((reader, writer), (remote, upstream)))
            while not task.done():
                await asyncio.wait([task], timeout=1)
                if self.current() != config or (self.state != "passed" and not self.lock.locked()):
                    break
        except (OSError, ValueError, KeyError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            if dialing and self.state == "passed":
                self.recheck.set()
        finally:
            if task and not task.done():
                task.cancel()
            if upstream:
                upstream.close()
            writer.close()


if __name__ == "__main__":
    try:
        from fclaude import _airlock_api_request
        value = sys.stdin.buffer.read(4097).decode("utf-8")
        if len(value.encode()) > 4096:
            raise ValueError()
        if value != "check":
            configure(value)
        print(_airlock_api_request("POST", "/api/network", {})["network"])
    except ValueError:
        print("rejected")
    except Exception:
        print("unavailable")
