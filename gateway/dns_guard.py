#!/usr/bin/env python3
"""Controlled DNS Guard for fclaude gateway.

- Listens on UDP and TCP port 5353 (nftables redirects sandbox :53 here).
- Enforces profile allow_domains / block_domains policy.
- Blocks AAAA (IPv6) queries cleanly (returns empty NOERROR) to eliminate IPv6 leaks.
- Resolves allowed queries via DNS-over-HTTPS (RFC 8484, TCP/443) through Xray SOCKS5
  (127.0.0.1:10808), which works through all residential SS/VLESS nodes (even when port 53
  is blocked) with zero host DNS leak and end-to-end DNS encryption.
- Includes a small thread-safe TTL cache and logs every query to /var/log/fclaude/audit.jsonl.
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import socketserver
import ssl
import struct
import threading
import time
from typing import Any
from urllib.parse import urlparse

import socks
import yaml
from dnslib import QTYPE, RCODE, DNSRecord

POLICY_PATH = os.environ.get("FCLAUDE_PROFILE_PATH", "/etc/fclaude/profile.yaml")
AUDIT_PATH = os.environ.get("FCLAUDE_AUDIT_LOG", "/var/log/fclaude/audit.jsonl")
SOCKS_HOST = os.environ.get("FCLAUDE_SOCKS_HOST", "127.0.0.1")
SOCKS_PORT = int(os.environ.get("FCLAUDE_SOCKS_PORT", "10808"))
LISTEN_HOST = os.environ.get("DNS_GUARD_LISTEN", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("DNS_GUARD_PORT", "5353"))

_audit_lock = threading.Lock()
_policy_cache: dict[str, Any] = {"mtime": 0.0, "data": {}}
_dns_cache_lock = threading.Lock()
_dns_cache: dict[tuple[str, str], tuple[float, bytes]] = {}
_ssl_ctx = ssl.create_default_context()


def load_policy() -> dict[str, Any]:
    try:
        mtime = os.path.getmtime(POLICY_PATH)
        if mtime != _policy_cache["mtime"]:
            with open(POLICY_PATH, "r", encoding="utf-8") as f:
                _policy_cache["data"] = yaml.safe_load(f) or {}
                _policy_cache["mtime"] = mtime
    except Exception:
        pass
    return _policy_cache["data"]


def match_domain(qname: str, patterns: list[str]) -> bool:
    name = qname.rstrip(".").lower()
    for pat in patterns:
        p = pat.strip().lstrip(".").lower()
        if not p:
            continue
        if name == p or name.endswith("." + p):
            return True
    return False


MAX_AUDIT_BYTES = int(os.environ.get("FCLAUDE_MAX_AUDIT_BYTES", str(10 * 1024 * 1024)))


def audit_dns(event: dict[str, Any]) -> None:
    event["ts"] = round(time.time(), 3)
    event["kind"] = "dns"
    line = json.dumps(event, ensure_ascii=False)
    with _audit_lock:
        try:
            if os.path.exists(AUDIT_PATH) and os.path.getsize(AUDIT_PATH) >= MAX_AUDIT_BYTES:
                os.replace(AUDIT_PATH, AUDIT_PATH + ".1")
            with open(AUDIT_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass


class _SocksHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection tunneling through local Xray SOCKS5 (thread-safe, no global monkeypatch)."""

    def connect(self) -> None:
        raw_sock = socks.socksocket(socket.AF_INET, socket.SOCK_STREAM)
        raw_sock.set_proxy(socks.SOCKS5, SOCKS_HOST, SOCKS_PORT, rdns=True)
        raw_sock.settimeout(self.timeout)
        raw_sock.connect((self.host, self.port))
        self.sock = self._context.wrap_socket(raw_sock, server_hostname=self.host)


def _doh_endpoint(dns_server: str) -> tuple[str, int, str]:
    ds = (dns_server or "1.1.1.1").strip()
    if ds.startswith("https://"):
        p = urlparse(ds)
        return (p.hostname or "1.1.1.1", p.port or 443, p.path or "/dns-query")
    return (ds, 443, "/dns-query")


def forward_doh_via_socks(raw_query: bytes, dns_server: str, timeout: float = 10.0) -> bytes:
    host, port, path = _doh_endpoint(dns_server)
    conn = _SocksHTTPSConnection(host, port, timeout=timeout, context=_ssl_ctx)
    try:
        conn.request(
            "POST",
            path,
            body=raw_query,
            headers={
                "Host": host,
                "Content-Type": "application/dns-message",
                "Accept": "application/dns-message",
                "Content-Length": str(len(raw_query)),
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise RuntimeError(f"DoH HTTP {resp.status} from {host}{path}")
        return body
    finally:
        conn.close()


def _recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Unexpected EOF reading DNS TCP request")
        buf.extend(chunk)
    return bytes(buf)


def handle_dns_packet(raw_query: bytes, client_ip: str, proto: str) -> bytes:
    req = DNSRecord.parse(raw_query)
    txid = req.header.id
    q = req.q
    qname = str(q.qname).rstrip(".").lower()
    qtype = QTYPE.get(q.qtype, str(q.qtype))

    profile = load_policy()
    net_policy = profile.get("network_policy") or {}
    mode = str(net_policy.get("mode", "observe")).lower()
    allow_domains = list(net_policy.get("allow_domains") or [])
    block_domains = list(net_policy.get("block_domains") or [])
    telemetry_hosts = list((profile.get("telemetry") or {}).get("hosts") or [])
    dns_server = (
        os.environ.get("FCLAUDE_DNS_SERVER")
        or (profile.get("upstream") or {}).get("dns_server")
        or "1.1.1.1"
    )

    # Suppress AAAA so clients cleanly stay on IPv4
    if qtype == "AAAA":
        reply = req.reply()
        audit_dns(
            {
                "client": client_ip,
                "proto": proto,
                "qname": qname,
                "qtype": qtype,
                "action": "suppress_ipv6",
                "answers": [],
            }
        )
        return reply.pack()

    if match_domain(qname, block_domains):
        reply = req.reply()
        reply.header.rcode = RCODE.NXDOMAIN
        audit_dns(
            {
                "client": client_ip,
                "proto": proto,
                "qname": qname,
                "qtype": qtype,
                "action": "blocked_denylist",
                "answers": [],
            }
        )
        return reply.pack()

    effective_allow = allow_domains + telemetry_hosts
    if mode == "strict" and not match_domain(qname, effective_allow):
        reply = req.reply()
        reply.header.rcode = RCODE.NXDOMAIN
        audit_dns(
            {
                "client": client_ip,
                "proto": proto,
                "qname": qname,
                "qtype": qtype,
                "action": "blocked_strict",
                "answers": [],
            }
        )
        return reply.pack()

    # Check TTL cache
    cache_key = (qname, qtype)
    now = time.time()
    with _dns_cache_lock:
        hit = _dns_cache.get(cache_key)
        if hit and hit[0] > now:
            cached_resp = struct.pack("!H", txid) + hit[1][2:]
            resp = DNSRecord.parse(cached_resp)
            answers = [f"{QTYPE.get(rr.rtype, rr.rtype)}:{rr.rdata}" for rr in resp.rr]
            audit_dns(
                {
                    "client": client_ip,
                    "proto": proto,
                    "qname": qname,
                    "qtype": qtype,
                    "action": "allow_cached",
                    "dns_server": dns_server,
                    "answers": answers,
                }
            )
            return cached_resp

    try:
        raw_resp = forward_doh_via_socks(raw_query, dns_server)
        resp = DNSRecord.parse(raw_resp)
        answers = [f"{QTYPE.get(rr.rtype, rr.rtype)}:{rr.rdata}" for rr in resp.rr]
        min_ttl = min((rr.ttl for rr in resp.rr), default=30)
        ttl = max(15, min(int(min_ttl), 300))
        if resp.header.rcode == RCODE.NOERROR and resp.rr:
            with _dns_cache_lock:
                _dns_cache[cache_key] = (now + ttl, raw_resp)
        audit_dns(
            {
                "client": client_ip,
                "proto": proto,
                "qname": qname,
                "qtype": qtype,
                "action": "allow_doh",
                "dns_server": dns_server,
                "answers": answers,
            }
        )
        return raw_resp
    except Exception as exc:
        reply = req.reply()
        reply.header.rcode = RCODE.SERVFAIL
        audit_dns(
            {
                "client": client_ip,
                "proto": proto,
                "qname": qname,
                "qtype": qtype,
                "action": "upstream_error",
                "error": str(exc),
            }
        )
        return reply.pack()


class UDPHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        data, sock = self.request
        resp = handle_dns_packet(data, self.client_address[0], "udp")
        sock.sendto(resp, self.client_address)


class TCPHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        try:
            hdr = _recv_exact(self.request, 2)
            length = struct.unpack("!H", hdr)[0]
            data = _recv_exact(self.request, length)
            resp = handle_dns_packet(data, self.client_address[0], "tcp")
            self.request.sendall(struct.pack("!H", len(resp)) + resp)
        except Exception:
            pass


class ThreadedUDPServer(socketserver.ThreadingMixIn, socketserver.UDPServer):
    allow_reuse_address = True
    daemon_threads = True


class ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    udp_srv = ThreadedUDPServer((LISTEN_HOST, LISTEN_PORT), UDPHandler)
    tcp_srv = ThreadedTCPServer((LISTEN_HOST, LISTEN_PORT), TCPHandler)
    threading.Thread(target=udp_srv.serve_forever, daemon=True).start()
    print(f"[dns_guard] Listening on {LISTEN_HOST}:{LISTEN_PORT} (UDP+TCP) -> DoH via socks5://{SOCKS_HOST}:{SOCKS_PORT}")
    tcp_srv.serve_forever()


if __name__ == "__main__":
    main()
