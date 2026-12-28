#!/usr/bin/env python3
"""Optional one-way reverse TCP preview bridge (Gateway -> Sandbox dev server).

Allows safely previewing frontend dev servers (e.g. Vite/Next.js on sandbox:5173)
via SSH loopback tunnel without giving the sandbox any outbound host/LAN access.
"""

from __future__ import annotations

import os
import select
import socket
import threading

LISTEN_HOST = "0.0.0.0"
LISTEN_PORT = int(os.environ.get("FCLAUDE_PREVIEW_LISTEN_PORT", "8090"))
TARGET_HOST = os.environ.get("FCLAUDE_SANDBOX_IP", "10.200.10.10")
TARGET_PORT = int(os.environ.get("FCLAUDE_PREVIEW_TARGET_PORT", "5173"))


def _pump(src: socket.socket, dst: socket.socket) -> None:
    sockets = [src, dst]
    try:
        while True:
            readable, _, _ = select.select(sockets, [], [], 60)
            if not readable:
                continue
            for s in readable:
                data = s.recv(16384)
                if not data:
                    return
                peer = dst if s is src else src
                peer.sendall(data)
    except Exception:
        pass
    finally:
        for s in sockets:
            try:
                s.close()
            except Exception:
                pass


def _handle(client: socket.socket) -> None:
    try:
        upstream = socket.create_connection((TARGET_HOST, TARGET_PORT), timeout=5)
    except Exception:
        client.close()
        return
    _pump(client, upstream)


def main() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((LISTEN_HOST, LISTEN_PORT))
    srv.listen(64)
    print(f"[preview_bridge] Forwarding :{LISTEN_PORT} -> {TARGET_HOST}:{TARGET_PORT}")
    while True:
        c, _ = srv.accept()
        threading.Thread(target=_handle, args=(c,), daemon=True).start()


if __name__ == "__main__":
    main()
