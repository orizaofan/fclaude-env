"""Minimal Prism CLI for standard servers. No profile or gateway dependencies."""
import http.client
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request
from collections import deque

from prism_sessions import KEY, session_key

ROOT = Path(__file__).resolve().parents[1]
SB_NAME = "fclaude-sandbox"
os.environ["PATH"] = str(ROOT / "bin") + ":/usr/local/bin:/usr/bin:/bin"
TOKEN = ROOT / ".runtime/airlock/token"


def _airlock_api_request(method, path, payload=None, *, session=None):
    key = session_key() if session is None else session
    if key != "main":
        if not KEY.fullmatch(key):
            raise ValueError("无效会话")
        path += ("&" if "?" in path else "?") + "session=" + key
    req = urllib.request.Request(
        "http://127.0.0.1:18083" + path, method=method,
        headers={"Authorization": "Bearer " + TOKEN.read_text().strip(),
                 "Content-Type": "application/json"},
        data=None if payload is None else json.dumps(payload).encode())
    with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(req, timeout=130) as r:
        return json.load(r)


def _start_airlock():
    prefix = ["sudo", "-n"] if os.getuid() else []
    subprocess.run(prefix + ["systemctl", "start", "prism-console.service"], check=True)


def check_http(path, expected, cookie=False):
    conn = http.client.HTTPConnection("127.0.0.1", 18083, timeout=5)
    try:
        conn.request("GET", path)
        r = conn.getresponse()
        if r.status != expected or (cookie and not r.getheader("Set-Cookie")):
            raise RuntimeError("console verification failed")
    finally:
        conn.close()


def verify():
    import studio_terminal
    import terminal_mirror
    from studio_console import ASSETS
    if not all((ROOT / "scripts" / name).is_file() for name, _ in ASSETS.values()):
        raise RuntimeError("missing console asset")
    for attempt in range(30):
        try:
            status = _airlock_api_request("GET", "/api/status")
            break
        except OSError:
            if attempt == 29:
                raise
            time.sleep(1)
    sessions = _airlock_api_request("GET", "/api/sessions")["items"]
    if (status["profile"] != "prism-standard" or not status["sandbox_running"]
            or status["sandbox_paused"] or TOKEN.stat().st_mode & 0o077
            or not any(row["id"] == "main" and row["status"] != "unknown" for row in sessions)):
        raise RuntimeError("service not ready")
    network = _airlock_api_request("POST", "/api/network", {})["network"]
    if network not in ("passed", "missing"):
        raise RuntimeError("network preflight failed")
    check_http("/api/status", 401)
    ticket = _airlock_api_request("POST", "/api/console-link", {})["ticket"]
    check_http("/console?ticket=" + ticket, 302, True)
    check_http("/console?ticket=" + ticket, 401)
    subprocess.run(["tmux", "-V"], check=True, stdout=subprocess.DEVNULL)
    inside = ["docker", "exec", SB_NAME, "/usr/local/bin/enter-dev"]
    subprocess.run(inside + ["bash", "-lc", """
        set -eu
        test "$(id -u)" -ne 0
        test -w "$HOME" && test -w /workspace || exit 1
        claude --version >/dev/null
        s=prism-test-$$
        tmux -L "$s" new-session -d -s smoke 'sleep 20'
        trap 'tmux -L "$s" kill-server' EXIT
        tmux -L "$s" has-session -t smoke
    """], check=True)
    try:
        auth = subprocess.run(inside + ["claude", "auth", "status"], timeout=15,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
    except subprocess.TimeoutExpired:
        auth = False
    print("auth" if auth else "login")
    print("configured" if status["translator_configured"] else "unconfigured")


def mirror():
    from studio_terminal import AIRLOCK_DIR, format_turn
    path = AIRLOCK_DIR / "mirror.jsonl"
    while not path.exists():
        time.sleep(0.5)
    with path.open() as f:
        lines = deque(f, maxlen=200)
        while True:
            line = lines.popleft() if lines else f.readline()
            if not line:
                time.sleep(0.3)
                continue
            try:
                print(format_turn(json.loads(line)), flush=True)
            except ValueError:
                continue


if __name__ == "__main__":
    command = sys.argv[1:2]
    if command == ["studio"]:
        from studio_terminal import launch
        launch()
    elif command == ["mirror"]:
        mirror()
    elif command == ["verify"]:
        verify()
    else:
        sys.exit("Prism: studio | mirror | verify")
