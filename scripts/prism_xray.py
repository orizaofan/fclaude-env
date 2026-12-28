"""Per-server Xray client. Its only outbound is the configured upstream."""
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import secrets
import socket
import subprocess
import tempfile
import time
import urllib.request
from urllib.parse import urlsplit
from zipfile import ZipFile

from vless_to_xray import build_shadowsocks_outbound, build_vless_outbound

RELEASE = "26.12.22"
ASSETS = {
    "x86_64": ("64", "70d9c5eaee8950b117c1a00ee118ae1e65d3bfd4217c7447a4b37b0cb9d7d34e"),
    "aarch64": ("arm64-v8a", "8285bb6947cd549abdee391ec022860bdf1230a410b4fc57bd2ecbedbe9c4bd6"),
}
BINARY = Path(__file__).resolve().parents[1] / "bin" / ("xray-" + RELEASE)


def install():
    arch, digest = ASSETS[platform.machine()]
    url = f"https://github.com/XTLS/Xray-core/releases/download/v{RELEASE}/Xray-linux-{arch}.zip"
    with urllib.request.urlopen(url, timeout=60) as res:
        archive = res.read(64 << 20)
    if hashlib.sha256(archive).hexdigest() != digest:
        raise RuntimeError("Invalid Xray release digest")
    with ZipFile(io.BytesIO(archive)) as files:
        data = files.read("xray")
    with tempfile.NamedTemporaryFile(dir=BINARY.parent, delete=False) as f:
        f.write(data)
        os.fchmod(f.fileno(), 0o700)
    os.replace(f.name, BINARY)
    subprocess.run([BINARY, "version"], check=True, stdout=subprocess.DEVNULL, timeout=5)


def outbound(value):
    if value.startswith("ss://"):
        if urlsplit(value).query:
            raise ValueError("Shadowsocks plugins are not supported")
        item = build_shadowsocks_outbound(value)
        peer = item["settings"]["servers"][0]
        length = {"2022-blake3-aes-128-gcm": 16, "2022-blake3-aes-256-gcm": 32,
                  "2022-blake3-chacha20-poly1305": 32}.get(peer["method"])
        if not length or not peer["address"] or not 1 <= peer["port"] <= 65535:
            raise ValueError("Invalid Shadowsocks 2022 endpoint")
        for key in peer["password"].split(":"):
            if len(base64.b64decode(key, validate=True)) != length:
                raise ValueError("Invalid Shadowsocks 2022 credentials")
        item["settings"] = peer
        return item
    item = build_vless_outbound(value)
    stream = item["streamSettings"]
    if (stream["security"] not in ("tls", "reality")
            or stream["network"] not in ("tcp", "ws", "grpc", "xhttp", "httpupgrade")
            or stream.get("tlsSettings", {}).get("allowInsecure")
            or not 1 <= item["settings"]["vnext"][0]["port"] <= 65535):
        raise ValueError()
    # The original gateway uses an older Xray schema. Keep that installation intact.
    peer = item["settings"]["vnext"][0]
    item["settings"] = dict(peer["users"][0], address=peer["address"], port=peer["port"])
    stream.get("tlsSettings", {}).pop("allowInsecure", None)
    ws = stream.get("wsSettings", {})
    if "headers" in ws:
        ws["host"] = ws.pop("headers")["Host"]
    if "realitySettings" in stream:
        settings = stream["realitySettings"]
        settings["password"] = settings.pop("publicKey")
    return item


class Client:
    def __init__(self):
        self.proc = self.endpoint = self.value = None

    def stop(self):
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = self.endpoint = self.value = None

    def prepare(self, value):
        if value == self.value and self.proc is not None and self.proc.poll() is None:
            return
        self.stop()
        if not value or not value.startswith(("vless://", "ss://")):
            return
        user, password = secrets.token_hex(12), secrets.token_hex(24)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        data = {"log": {"loglevel": "none"},
                "inbounds": [{"listen": "127.0.0.1", "port": port, "protocol": "socks",
                              "settings": {"auth": "password", "udp": False,
                                           "accounts": [{"user": user, "pass": password}]}}],
                "outbounds": [outbound(value)]}
        self.proc = subprocess.Popen([BINARY, "run", "-c", "stdin:"], stdin=subprocess.PIPE,
                                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        with self.proc.stdin as pipe:
            pipe.write(json.dumps(data).encode())
        for _ in range(60):
            if self.proc.poll() is not None:
                break
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    self.endpoint = (urlsplit(f"socks5://127.0.0.1:{port}"), user.encode(), password.encode())
                    self.value = value
                    return
            except OSError:
                time.sleep(0.05)
        self.stop()
        raise OSError("Xray client unavailable")


if __name__ == "__main__":
    install()
