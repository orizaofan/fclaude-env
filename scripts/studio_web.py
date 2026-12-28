"""Keep the Mac's private Prism Console forward alive while its browser is open."""
import fcntl
import os
from pathlib import Path
import socket
import stat
import subprocess
import sys
import time

PORT = 18083
IDLE_SECONDS = 20 * 60
SSH = "/usr/bin/ssh"


def control_path(host):
    return Path(f".runtime/studio-web-{host}.sock")


def control(host):
    return [SSH, "-S", str(control_path(host))]


def running(host):
    try:
        return subprocess.run(control(host) + ["-O", "check", host],
                              capture_output=True, timeout=3).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def free_control_path(path):
    """Never let ssh silently start a non-multiplexed orphan after a crash."""
    try:
        before = path.lstat()
        if not stat.S_ISSOCK(before.st_mode) or before.st_uid != os.getuid():
            return False
        with socket.socket(socket.AF_UNIX) as probe:
            probe.settimeout(1)
            try:
                probe.connect(str(path))
            except ConnectionRefusedError:
                if os.path.samestat(before, path.lstat()):
                    path.unlink()
                    return True
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def start(host, retry=False):
    if not free_control_path(control_path(host)):
        return False
    # -N keeps this master dedicated to the local forward. ControlPersist's
    # timer measures mux sessions, not the lifetime of a browser tab.
    args = control(host) + [
        "-fMN", "-o", "ControlPersist=no", "-o", "ExitOnForwardFailure=yes",
        "-o", "ConnectTimeout=12", "-o", "ServerAliveInterval=5",
        "-o", "ServerAliveCountMax=2", "-L", f"127.0.0.1:{PORT}:127.0.0.1:18083",
    ]
    if retry:
        args.extend(["-o", "BatchMode=yes"])
    try:
        return subprocess.run(args + [host], timeout=25 if retry else None).returncode == 0
    except subprocess.TimeoutExpired:
        return False


def browser_connected():
    # Query only the local port. No message contents or credentials.
    try:
        return subprocess.run(
            ["/usr/sbin/lsof", "-nP", "-t", f"-iTCP@127.0.0.1:{PORT}", "-sTCP:ESTABLISHED"],
            capture_output=True, timeout=4,
        ).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def supervise(host):
    last_use = time.monotonic()
    next_check = last_use
    failures = 0
    while True:
        time.sleep(2)
        if not running(host):
            if failures >= 10 or time.monotonic() - last_use > IDLE_SECONDS:
                return
            if failures:
                time.sleep(min(2 ** failures, 15))
            failures += 1
            start(host, retry=True)
            continue
        failures = 0
        now = time.monotonic()
        if now >= next_check:
            next_check = now + 30
            if browser_connected():
                last_use = now
            elif now - last_use > IDLE_SECONDS:
                subprocess.run(control(host) + ["-O", "exit", host], timeout=5)
                return


def ensure(host):
    # Only one detached watcher per local port, including concurrent launches.
    with open(f".runtime/studio-web-{PORT}.lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            for _ in range(30):
                if running(host):
                    return
                time.sleep(1)
            raise SystemExit("Web 隧道正在恢复或端口已被占用，请稍后重试")
        if not running(host) and not start(host):
            raise SystemExit("无法建立 棱镜控制台隧道")
        if not running(host):
            raise SystemExit("无法确认 棱镜控制台隧道")
        subprocess.Popen(
            [sys.executable, "-B", str(Path(__file__).resolve()), host, str(lock.fileno())],
            pass_fds=(lock.fileno(),), start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )


if __name__ == "__main__":
    host = sys.argv[1]
    if len(sys.argv) == 2:
        ensure(host)
    else:
        with os.fdopen(int(sys.argv[2]), "a"):
            supervise(host)
