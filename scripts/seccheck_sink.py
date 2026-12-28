#!/usr/bin/env python3
"""Host-side gVisor seccheck remote sink & active behavioral circuit-breaker.

Listens on a 0600 Unix SEQPACKET socket, completes gVisor's wire v1 handshake, decodes
Sentry protobuf trace points (sentry/execve, syscall/connect, sentry/clone), writes
redacted behavioral audit records with automatic log rotation, and enforces real-time
containment rules (`alert`, `pause`, or `kill` on blocked binaries / exec storms).

Completely invisible to processes inside the gVisor sandbox.
"""

from __future__ import annotations

import argparse
from collections import deque
import ipaddress
import json
import os
from pathlib import Path
import signal
import socket
import struct
import subprocess
import threading
import time
from typing import Any, Callable

try:
    import yaml
except Exception:  # pragma: no cover
    yaml = None  # type: ignore[assignment]

MSG_TYPES = {
    1: "container/start",
    2: "sentry/clone",
    3: "sentry/execve",
    4: "sentry/exit_notify_parent",
    5: "sentry/task_exit",
    10: "syscall/connect",
}

HANDSHAKE_V1 = b"\x08\x01"  # Handshake{version: 1}
SECRET_ARG_KEYS = ("KEY", "TOKEN", "SECRET", "PASSWORD", "PASS", "AUTH", "COOKIE", "CRED")
DEFAULT_MAX_LOG_BYTES = 10 * 1024 * 1024


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    shift = 0
    val = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7
    raise ValueError("truncated varint")


def parse_proto_fields(buf: bytes) -> dict[int, list[Any]]:
    """Minimal protobuf wire decoder (varint, 64-bit, length-delimited, 32-bit)."""
    fields: dict[int, list[Any]] = {}
    pos = 0
    end = len(buf)
    while pos < end:
        tag, pos = _read_varint(buf, pos)
        field_num = tag >> 3
        wire_type = tag & 0x07
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
        elif wire_type == 1:
            val = buf[pos : pos + 8]
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            val = buf[pos : pos + length]
            pos += length
        elif wire_type == 5:
            val = buf[pos : pos + 4]
            pos += 4
        else:
            break
        fields.setdefault(field_num, []).append(val)
    return fields


def _decode_str(raw: bytes, limit: int = 256) -> str:
    return raw.decode("utf-8", errors="replace")[:limit]


def _parse_context(raw: bytes) -> dict[str, Any]:
    f = parse_proto_fields(raw)
    ctx: dict[str, Any] = {}
    if 2 in f:
        ctx["tid"] = f[2][0]
    if 8 in f and isinstance(f[8][0], bytes):
        ctx["cwd"] = _decode_str(f[8][0], 256)
    if 9 in f and isinstance(f[9][0], bytes):
        ctx["process"] = _decode_str(f[9][0], 128)
    return ctx


def _parse_sockaddr(raw: bytes) -> str:
    if len(raw) >= 8:
        family = struct.unpack_from("<H", raw, 0)[0]
        if family == socket.AF_INET:
            port = struct.unpack_from("!H", raw, 2)[0]
            ip = socket.inet_ntop(socket.AF_INET, raw[4:8])
            return f"{ip}:{port}"
        if family == socket.AF_INET6 and len(raw) >= 24:
            port = struct.unpack_from("!H", raw, 2)[0]
            ip = socket.inet_ntop(socket.AF_INET6, raw[8:24])
            return f"[{ip}]:{port}"
        if family == socket.AF_UNIX:
            path = raw[2:].split(b"\x00", 1)[0]
            return "unix:" + _decode_str(path, 128)
    return f"family_raw({len(raw)}B)"


def _redact_arg(arg: str) -> str:
    if "=" in arg:
        k, _ = arg.split("=", 1)
        ku = k.upper()
        if any(tok in ku for tok in SECRET_ARG_KEYS):
            return f"{k}=<redacted>"
    return arg


def decode_point(msg_type: int, dropped: int, payload: bytes) -> dict[str, Any]:
    event: dict[str, Any] = {
        "ts": round(time.time(), 3),
        "kind": MSG_TYPES.get(msg_type, f"msg_{msg_type}"),
    }
    if dropped:
        event["dropped"] = dropped

    try:
        f = parse_proto_fields(payload)
    except Exception:
        return event

    if 1 in f and isinstance(f[1][0], bytes):
        event.update(_parse_context(f[1][0]))

    if msg_type == 3:  # sentry/execve (intentionally never logs env)
        if 2 in f and isinstance(f[2][0], bytes):
            event["binary"] = _decode_str(f[2][0], 256)
        if 3 in f:
            argv = [_redact_arg(_decode_str(a, 128)) for a in f[3][:12] if isinstance(a, bytes)]
            event["argv"] = argv
    elif msg_type == 10:  # syscall/connect
        if 4 in f and isinstance(f[4][0], bytes):
            event["addr"] = _parse_sockaddr(f[4][0])
    elif msg_type == 2:  # sentry/clone
        if 3 in f:
            event["created_tid"] = f[3][0]

    return event


class BehaviorGuard:
    """Real-time behavioral rule evaluator and sandbox circuit-breaker."""

    def __init__(
        self,
        profile_path: Path | None = None,
        container_name: str = "fclaude-sandbox",
        action_runner: Callable[[str, str], None] | None = None,
    ) -> None:
        self.profile_path = profile_path
        self.container_name = container_name
        self.action_runner = action_runner or self._default_action_runner
        self._mtime = 0.0
        self._policy: dict[str, Any] = {}
        self._exec_window: deque[float] = deque()
        self._last_enforcement_ts = 0.0
        self._lock = threading.Lock()

    def _load_policy(self) -> dict[str, Any]:
        if not self.profile_path or yaml is None or not self.profile_path.is_file():
            return self._policy
        try:
            mtime = self.profile_path.stat().st_mtime
            if mtime != self._mtime:
                data = yaml.safe_load(self.profile_path.read_text(encoding="utf-8")) or {}
                self._policy = data.get("behavior_policy") or {}
                self._mtime = mtime
        except Exception:
            pass
        return self._policy

    def _default_action_runner(self, action: str, container: str) -> None:
        if action == "pause":
            subprocess.run(["docker", "pause", container], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif action == "kill":
            subprocess.run(["docker", "kill", container], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def max_log_bytes(self) -> int:
        pol = self._load_policy()
        return int(pol.get("max_log_bytes") or DEFAULT_MAX_LOG_BYTES)

    def evaluate(self, event: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            pol = self._load_policy()
            if not pol:
                return None

            kind = event.get("kind")
            now = float(event.get("ts") or time.time())
            action = str(pol.get("on_violation") or "alert").lower()
            if action not in ("alert", "pause", "kill"):
                action = "alert"

            reason: str | None = None

            if kind == "sentry/execve":
                blocked = {str(b).strip().lower() for b in (pol.get("blocked_binaries") or []) if str(b).strip()}
                binary = str(event.get("binary") or "")
                base = os.path.basename(binary).lower()
                argv0 = ""
                if isinstance(event.get("argv"), list) and event["argv"]:
                    argv0 = os.path.basename(str(event["argv"][0])).lower()
                if base in blocked or (argv0 and argv0 in blocked):
                    reason = f"blocked_binary:{base or argv0}"

                max_rate = int(pol.get("max_exec_per_5s") or 0)
                if max_rate > 0:
                    cutoff = now - 5.0
                    while self._exec_window and self._exec_window[0] < cutoff:
                        self._exec_window.popleft()
                    self._exec_window.append(now)
                    if reason is None and len(self._exec_window) > max_rate:
                        reason = f"exec_storm:{len(self._exec_window)}_in_5s"

            elif kind == "syscall/connect":
                addr = str(event.get("addr") or "")
                if addr and not addr.startswith("unix:") and ":" in addr and not addr.startswith("["):
                    ip_str, port_str = addr.rsplit(":", 1)
                    try:
                        ip_obj = ipaddress.IPv4Address(ip_str)
                        is_allowed_local = ip_obj.is_loopback or (ip_str == "10.200.10.2" and port_str == "53")
                        if not is_allowed_local and (ip_obj.is_private or ip_obj.is_link_local):
                            if pol.get("block_private_connect", False):
                                reason = f"private_connect:{addr}"
                            elif pol.get("alert_private_connect", True):
                                return {
                                    "ts": round(now, 3),
                                    "kind": "behavior_violation",
                                    "reason": f"private_connect:{addr}",
                                    "action": "alert",
                                    "tid": event.get("tid"),
                                    "process": event.get("process"),
                                }
                    except ValueError:
                        pass

            if not reason:
                return None

            enforced = action
            if action in ("pause", "kill"):
                if now - self._last_enforcement_ts >= 3.0:
                    self._last_enforcement_ts = now
                    self.action_runner(action, self.container_name)
                else:
                    enforced = f"{action}_cooldown"

            return {
                "ts": round(now, 3),
                "kind": "behavior_violation",
                "reason": reason,
                "action": enforced,
                "tid": event.get("tid"),
                "process": event.get("process"),
                "binary": event.get("binary"),
            }


def _append_jsonl(log_path: Path, obj: dict[str, Any], max_bytes: int, lock: threading.Lock) -> None:
    line = json.dumps(obj, ensure_ascii=False)
    with lock:
        if log_path.exists() and log_path.stat().st_size >= max_bytes:
            os.replace(log_path, str(log_path) + ".1")
        with open(log_path, "a", encoding="utf-8") as fp:
            fp.write(line + "\n")


def serve(sock_path: Path, log_path: Path, guard: BehaviorGuard) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    if sock_path.exists():
        sock_path.unlink()

    srv = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    srv.bind(str(sock_path))
    os.chmod(sock_path, 0o600)
    srv.listen(8)

    lock = threading.Lock()
    stop = threading.Event()

    def _on_signal(_sig: int, _frame: Any) -> None:
        stop.set()
        try:
            srv.close()
        except Exception:
            pass

    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    def handle_conn(conn: socket.socket) -> None:
        try:
            hs = conn.recv(1024)
            if not hs:
                return
            conn.sendall(HANDSHAKE_V1)
            while not stop.is_set():
                pkt = conn.recv(65536)
                if not pkt:
                    break
                if len(pkt) < 8:
                    continue
                hdr_size, msg_type, dropped = struct.unpack_from("<HHI", pkt, 0)
                if hdr_size > len(pkt):
                    continue
                ev = decode_point(msg_type, dropped, pkt[hdr_size:])
                max_b = guard.max_log_bytes()
                _append_jsonl(log_path, ev, max_b, lock)
                violation = guard.evaluate(ev)
                if violation is not None:
                    _append_jsonl(log_path, violation, max_b, lock)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    try:
        while not stop.is_set():
            try:
                conn, _ = srv.accept()
            except OSError:
                break
            threading.Thread(target=handle_conn, args=(conn,), daemon=True).start()
    finally:
        try:
            sock_path.unlink()
        except FileNotFoundError:
            pass


def main() -> None:
    p = argparse.ArgumentParser(description="gVisor seccheck remote sink & circuit-breaker")
    p.add_argument("--socket", required=True)
    p.add_argument("--log", required=True)
    p.add_argument("--profile", default="")
    p.add_argument("--container", default="fclaude-sandbox")
    args = p.parse_args()
    prof = Path(args.profile) if args.profile else None
    guard = BehaviorGuard(profile_path=prof, container_name=args.container)
    serve(Path(args.socket), Path(args.log), guard)


if __name__ == "__main__":
    main()
