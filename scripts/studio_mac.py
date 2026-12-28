"""Mac-only clipboard receiver for one interactive Studio SSH connection."""

from __future__ import annotations

import base64
import fcntl
import hashlib
import plistlib
from pathlib import Path
import re
import os
import termios
import threading
import time
from prism_tty import relay, window_size
import secrets
import socket
import subprocess
import sys
import tempfile

MAX_BYTES = 4 * 1024 * 1024


def notification_app():
    """Build a private, stable app bundle on demand for macOS notification settings."""
    source = Path(__file__).with_name("PrismNotify.swift")
    root = Path.home() / "Library/Application Support/Prism"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    bundle = root / "Prism.app"
    version = hashlib.sha256(source.read_bytes()).hexdigest()
    info = dict(CFBundleExecutable="PrismNotify", CFBundleName="Prism",
                CFBundleDisplayName="Prism 棱镜", CFBundleIdentifier="local.prism.notifications",
                CFBundlePackageType="APPL", CFBundleVersion="1", LSUIElement=True,
                PrismSource=version)
    with (root / "build.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        binary = bundle / "Contents/MacOS/PrismNotify"
        if bundle.exists():
            meta = plistlib.loads((bundle / "Contents/Info.plist").read_bytes())
            if meta.get("CFBundleIdentifier") != info["CFBundleIdentifier"] or bundle.is_symlink():
                raise OSError("Unexpected notification bundle")
            if meta == info and binary.is_file():
                return binary
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            candidate = Path(tmp) / bundle.name
            mac = candidate / "Contents/MacOS"
            mac.mkdir(parents=True)
            (mac.parent / "Info.plist").write_bytes(plistlib.dumps(info))
            for args in (["/usr/bin/swiftc", str(source), "-o", str(mac / "PrismNotify")],
                         ["/usr/bin/codesign", "--force", "--sign", "-", str(candidate)]):
                subprocess.run(args, check=True, timeout=45, capture_output=True)
            old = Path(tmp) / "old.app"
            if bundle.exists():
                bundle.rename(old)
            try:
                candidate.rename(bundle)
            except OSError:
                if old.exists():
                    old.rename(bundle)
                raise
        return binary


def notify_mac(name, code):
    if code not in {"done","error","approval","test"} or not re.fullmatch(r"[\w -]{1,24}", name):
        return b"ER"
    try:
        result = subprocess.run([str(notification_app())], input=(name+"\n"+code).encode(),
                                timeout=40, capture_output=True)
        return {0:b"OK", 3:b"NO", 5:b"QU"}.get(result.returncode, b"ER")
    except subprocess.TimeoutExpired:
        return b"TO"
    except (OSError, ValueError, plistlib.InvalidFileException, subprocess.SubprocessError):
        return b"ER"


class LocalPaste:
    """Only a physical local Ctrl+V can stage one image for this SSH connection."""
    def __init__(self):
        self.image = b""
        self.expires = 0.0
        self.lock = threading.Lock()
        self.recent = {}
        self.waiting = []
        self.directory = None

    def expire(self):
        with self.lock:
            now = time.monotonic()
            self.waiting = [(t, b) for t, b in self.waiting if t > now]
            if now >= self.expires:
                self.image = b""
            self.recent = {k: v for k, v in self.recent.items() if v[0] > now}

    def preview(self, ref):
        # Only locally captured PNGs can be opened. Never accept paths or files from SSH.
        with self.lock:
            expires, image = self.recent.get(ref,(0,b""))
            if expires <= time.monotonic() or not self.directory:
                return False
            with tempfile.NamedTemporaryFile(suffix=".png",dir=self.directory,delete=False) as f:
                f.write(image)
            proc = subprocess.Popen(["/usr/bin/qlmanage","-p",f.name],
                                    stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
            def cleanup():
                proc.wait()
                try:
                    os.unlink(f.name)
                except FileNotFoundError:
                    pass
            threading.Thread(target=cleanup,daemon=True).start()
            return True

    def keypress(self, data):
        # A fast Ctrl+V, Ctrl+P can arrive in the same terminal read.
        if data not in (b"\x16", b"\x16\x10"):
            return
        script = """
        ObjC.import('AppKit')
        const board = $.NSPasteboard.generalPasteboard
        let png = board.dataForType($.NSPasteboardTypePNG)
        if (!png || png.isNil()) {
            const tiff = board.dataForType($.NSPasteboardTypeTIFF)
            if (tiff && !tiff.isNil())
                png = $.NSBitmapImageRep.imageRepWithData(tiff).representationUsingTypeProperties(4, $({}))
        }
        png && !png.isNil() && png.length <= 8388608 ? ObjC.unwrap(png.base64EncodedStringWithOptions(0)) : ''
        """
        with self.lock:
            if self.image and self.expires > time.monotonic():
                self.waiting.append((self.expires, self.image))
                del self.waiting[:-3]
            self.image = b""
            try:
                result = subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script],
                                        capture_output=True, timeout=5, check=True)
                self.image = base64.b64decode(result.stdout.strip(), validate=True)
                self.expires = time.monotonic() + 8
            except (ValueError, OSError, subprocess.SubprocessError):
                pass

    def take(self):
        with self.lock:
            now = time.monotonic()
            if self.waiting:
                expires, image = self.waiting.pop(0)
            else:
                expires, image = self.expires, self.image
                self.image = b""
            if not image or now >= expires:
                return b""
            self.recent={k:v for k,v in self.recent.items() if v[0]>now}
            self.recent[hashlib.sha256(image).hexdigest()]=(now+900,image)
            while len(self.recent)>4:
                del self.recent[next(iter(self.recent))]
            return image


def receive_copy(conn: socket.socket, paste=None) -> None:
    """Accept one bounded, complete UTF-8 message. Never read the clipboard."""
    conn.settimeout(4)
    with conn.makefile("rb") as stream:
        header = stream.read(4)
        if header == b"SHOW" and paste is not None:
            if paste.preview(stream.read(64).decode("ascii")):
                conn.sendall(b"OK")
            return
        if header == b"NOTE" and paste is not None:
            length=int.from_bytes(stream.read(2),"big")
            if not 0<length<=180:
                return
            name, _, code=stream.read(length).decode().partition("\n")
            conn.sendall(notify_mac(name, code))
            return
        if header == b"PNG!" and paste is not None:
            image = paste.take()
            conn.settimeout(20)
            conn.sendall(len(image).to_bytes(4, "big") + image)
            return
        size = int.from_bytes(header, "big")
        if len(header) != 4 or not 0 < size <= MAX_BYTES:
            return
        data = stream.read(size)
        if len(data) != size or b"\x00" in data:
            return
        data.decode("utf-8")
        result = subprocess.run(
            ["/usr/bin/pbcopy"], input=data, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            env=dict(os.environ, LC_ALL="en_US.UTF-8"), timeout=4,
        )
        if result.returncode == 0:
            conn.sendall(b"OK")


def launch(args: list[str]) -> int:
    # A private Unix socket on each end. No TCP listener and no clipboard
    # control sequences parsed from the terminal or its untrusted output.
    ssh, *options, command = args
    with tempfile.TemporaryDirectory(prefix="studio-", dir="/tmp") as tmp, socket.socket(
        socket.AF_UNIX, socket.SOCK_STREAM
    ) as listener:
        local = tmp + "/copy"
        remote = "/tmp/studio-copy-" + secrets.token_hex(16)
        listener.bind(local)
        listener.listen(2)
        listener.settimeout(0.25)
        command = f"export FCLAUDE_CLIP_SOCKET={remote} && {command}"
        # Keep the forward scoped to this viewer even with a shared SSH master.
        argv = [ssh, "-S", "none", "-R", f"{remote}:{local}", *options, command]
        paste = LocalPaste()
        paste.directory = tmp
        done = threading.Event()

        slots = threading.BoundedSemaphore(4)

        def respond(conn):
            try:
                with conn:
                    receive_copy(conn, paste)
            except (OSError, UnicodeError, subprocess.TimeoutExpired):
                pass
            finally:
                slots.release()

        def serve():
            while not done.is_set():
                paste.expire()
                try:
                    conn, _ = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    return
                # A macOS permission prompt must not stall clipboard transfers.
                if slots.acquire(blocking=False):
                    threading.Thread(target=respond, args=(conn,), daemon=True).start()
                else:
                    conn.close()

        threading.Thread(target=serve, daemon=True).start()
        try:
            if not os.isatty(0):
                with subprocess.Popen(argv) as proc:
                    proc.wait()
                    return proc.returncode
            master, slave = os.openpty()
            try:
                fcntl.ioctl(slave, termios.TIOCSWINSZ, window_size())
                with subprocess.Popen(argv, stdin=slave, stdout=slave, stderr=slave) as proc:
                    os.close(slave)
                    slave = -1
                    try:
                        relay(master, proc, paste.keypress)
                        return proc.wait(timeout=3)
                    finally:
                        if proc.poll() is None:
                            proc.terminate()
            finally:
                os.close(master)
                if slave >= 0:
                    os.close(slave)
        finally:
            done.set()


if __name__ == "__main__":
    sys.exit(launch(sys.argv[1:]))
