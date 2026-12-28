"""Opt-in integration test with a separate proxy process, sockets and disposable container."""

import asyncio
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import prism_network as network

ROOT = Path(__file__).resolve().parents[1]
os.environ["PATH"] = str(ROOT / "bin") + ":/usr/local/bin:/usr/bin:/bin"
OFFLINE = """
import socket,errno,time
for _ in range(30):
    for family,addr in [(socket.AF_INET,"192.0.2.1"),(socket.AF_INET6,"2001:db8::1")]:
        try:
            with socket.socket(family,socket.SOCK_STREAM) as sock:
                sock.settimeout(.5)
                if sock.connect_ex((addr,443)) not in (errno.ENETUNREACH,errno.EHOSTUNREACH,errno.EADDRNOTAVAIL,errno.EACCES):
                    raise RuntimeError('route detected')
        except OSError as e:
            if family!=socket.AF_INET6 or e.errno!=errno.EAFNOSUPPORT:raise
    with socket.create_connection(("127.0.0.1",17891),timeout=2) as c:
        c.sendall(b'CONNECT api.anthropic.com:443 HTTP/1.1\\r\\nHost: api.anthropic.com:443\\r\\n\\r\\n')
        try:
            if c.recv(256): raise RuntimeError('unexpected proxy response')
        except ConnectionResetError: pass
    time.sleep(.05)
"""


def docker(*args):
    return (
        subprocess.check_output(
            ["docker", *args], timeout=45, stderr=subprocess.DEVNULL
        )
        .strip()
        .decode()
    )


def trial(runtime):
    if runtime not in ("prism-runsc", "runc"):
        raise ValueError()
    value = network.read_config()
    if not value or not value.startswith(("vless://", "ss://")):
        raise RuntimeError("requires a configured standalone Xray client")
    image = docker("inspect", "-f", "{{.Image}}", "fclaude-sandbox")
    name = "prism-trial-" + secrets.token_hex(6)
    gate = network.Gate(name)
    with tempfile.TemporaryDirectory(dir=network.ROOT) as tmp:
        gate.directory = Path(tmp) / "net"
        gate.directory.mkdir(mode=0o711)
        gate.directory.chmod(0o711)
        threading.Thread(target=asyncio.run, args=(gate.serve(),), daemon=True).start()
        env = [
            opt
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy")
            for opt in ("-e", k + "=http://127.0.0.1:17891")
        ]
        wire = ROOT / "scripts/prism_wire.py"
        cid = docker(
            "run",
            "-d",
            "--name",
            name,
            "--runtime",
            runtime,
            "--init",
            "--network",
            "none",
            "--memory",
            "2g",
            "--cpus",
            "1",
            "--pids-limit",
            "512",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            *env,
            "--mount",
            f"type=bind,readonly,src={gate.directory},dst=/run/prism",
            "--mount",
            f"type=bind,readonly,src={wire},dst=/opt/prism_wire.py",
            image,
            "/usr/bin/python3",
            "-IB",
            "/opt/prism_wire.py",
            "serve",
        )
        try:

            def check(expected):
                if gate.check(True) != expected:
                    raise RuntimeError("unexpected state during " + expected)
                print(runtime, expected, flush=True)

            time.sleep(1)
            for cfg, expected in [
                ("", "missing"),
                (None, "invalid"),
                ("http://127.0.0.1:1", "blocked"),
            ]:
                gate.current = lambda cfg=cfg: cfg
                check(expected)
                docker("exec", cid, "python3", "-IB", "-c", OFFLINE)
            gate.current = lambda: value
            check("passed")
            gate.client.proc.kill()
            gate.client.proc.wait(5)
            # The previous preflight still says passed. Exercise that exact window.
            docker("exec", cid, "python3", "-IB", "-c", OFFLINE)
            print(
                runtime, "30/30 blocked per scenario (TCP4, TCP6, CONNECT)", flush=True
            )
            threading.Thread(target=gate.monitor, daemon=True).start()
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                if (
                    gate.client.proc is not None
                    and gate.client.proc.poll() is None
                    and not gate.lock.locked()
                    and gate.state == "passed"
                    and docker(
                        "exec", cid, "python3", "-IB", "/opt/prism_wire.py", "check"
                    )
                    == "passed"
                ):
                    print(runtime, "automatic recovery confirmed", flush=True)
                    return
                time.sleep(1)
            raise RuntimeError("automatic recovery timed out")
        finally:
            gate.client.stop()
            docker("rm", "-f", cid)


if __name__ == "__main__":
    from prism_fleet import audit

    try:
        trial(sys.argv[1])
    except Exception:
        audit(sys.argv[1], False)
        raise
    audit(sys.argv[1], True)
