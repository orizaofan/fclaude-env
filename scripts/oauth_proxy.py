#!/usr/bin/env python3
"""Temporary loopback-only OAuth browser SOCKS5 bridge.

Binds 127.0.0.1:<port> in the host network namespace, then switches into
`fclaude-gateway`'s network namespace via setns(CLONE_NEWNET) so accepted loopback
connections dial gateway's internal 127.0.0.1:10808 (Xray residential tunnel).

Zero Docker port bindings, zero nftables changes, zero sandbox exposure, and
vanishes immediately when terminated (Ctrl+C).
"""

from __future__ import annotations

import argparse
import ctypes
import os
import select
import signal
import socket
import threading
from typing import Any

CLONE_NEWNET = 0x40000000


def _enter_netns(pid: int) -> None:
    libc = ctypes.CDLL("libc.so.6", use_errno=True)
    ns_path = f"/proc/{pid}/ns/net"
    fd = os.open(ns_path, os.O_RDONLY)
    try:
        if libc.setns(fd, CLONE_NEWNET) != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
    finally:
        os.close(fd)


def _pump(a: socket.socket, b: socket.socket) -> None:
    socks = [a, b]
    try:
        while True:
            r, _, _ = select.select(socks, [], [], 60)
            if not r:
                continue
            for s in r:
                data = s.recv(16384)
                if not data:
                    return
                (b if s is a else a).sendall(data)
    except Exception:
        pass
    finally:
        for s in socks:
            try:
                s.close()
            except Exception:
                pass


def _handle(client: socket.socket, target_port: int) -> None:
    try:
        upstream = socket.create_connection(("127.0.0.1", target_port), timeout=6)
    except Exception:
        client.close()
        return
    _pump(client, upstream)


def main() -> None:
    p = argparse.ArgumentParser(description="Temporary loopback OAuth SOCKS5 bridge")
    p.add_argument("--gateway-pid", type=int, required=True)
    p.add_argument("--listen-port", type=int, default=10809)
    p.add_argument("--xray-port", type=int, default=10808)
    p.add_argument("--drop-uid", type=int, default=65534)
    p.add_argument("--drop-gid", type=int, default=65534)
    args = p.parse_args()

    # 1. Bind strictly on host 127.0.0.1 BEFORE switching into gateway netns
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", args.listen_port))
    srv.listen(64)

    # 2. Switch process network namespace to fclaude-gateway and drop root privileges
    _enter_netns(args.gateway_pid)
    if os.geteuid() == 0 and args.drop_uid > 0:
        os.setgroups([])
        os.setgid(args.drop_gid)
        os.setuid(args.drop_uid)

    stop = False

    def _on_sig(_sig: int, _frame: Any) -> None:
        nonlocal stop
        stop = True
        try:
            srv.close()
        except Exception:
            pass

    signal.signal(signal.SIGINT, _on_sig)
    signal.signal(signal.SIGTERM, _on_sig)

    print(
        f"[oauth-proxy] Active on host 127.0.0.1:{args.listen_port} -> gateway Xray 127.0.0.1:{args.xray_port}\n"
        f"  1) On your Mac: ssh -N -L {args.listen_port}:127.0.0.1:{args.listen_port} YOUR_SSH_ALIAS\n"
        f"  2) Open OAuth URL in browser with SOCKS5 127.0.0.1:{args.listen_port} (same residential IP as sandbox!)\n"
        f"  3) Press Ctrl+C here right after login completes.",
        flush=True,
    )

    while not stop:
        try:
            client, _ = srv.accept()
        except OSError:
            break
        threading.Thread(target=_handle, args=(client, args.xray_port), daemon=True).start()


if __name__ == "__main__":
    main()
