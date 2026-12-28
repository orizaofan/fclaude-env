"""Addon: Route outbound HTTPS flows through the local Go uTLS + HTTP/2 mimicry relay.

Runs AFTER OutboundGuard, PolicyGuard, TelemetryAudit, HeaderNormalizer, and
CredentialInjector so all security checks operate on the true https://<host>:443
request, then hands off outbound TLS + HTTP/2 framing to 127.0.0.1:18080 (`utls-relay`).
"""

from __future__ import annotations

import os

from mitmproxy import http

from common import get_profile

TOKEN_PATH = os.environ.get("FCLAUDE_UTLS_TOKEN_FILE", "/run/fclaude/utls.token")
RELAY_PORT = int(os.environ.get("FCLAUDE_UTLS_PORT", "18080"))

_cached_token: str | None = None


def _get_relay_token() -> str:
    global _cached_token
    if _cached_token is None:
        try:
            with open(TOKEN_PATH, "r", encoding="utf-8") as f:
                _cached_token = f.read().strip()
        except Exception:
            _cached_token = ""
    return _cached_token


class UtlsUpstream:
    def request(self, flow: http.HTTPFlow) -> None:
        if flow.response is not None:
            return

        utls_cfg = get_profile().get("utls") or {}
        if not utls_cfg.get("enabled", False):
            return

        req = flow.request
        if req.scheme != "https" or "upgrade" in req.headers:
            return

        token = _get_relay_token()
        if not token:
            return

        orig_host = req.pretty_host
        orig_port = req.port
        fp = str(utls_cfg.get("fingerprint") or "chrome").strip().lower()

        flow.metadata["orig_scheme"] = "https"
        flow.metadata["orig_host"] = orig_host
        flow.metadata["orig_port"] = orig_port
        flow.metadata["utls_fingerprint"] = fp

        req.headers["X-Fclaude-Relay-Token"] = token
        req.headers["X-Fclaude-Target-Host"] = orig_host
        req.headers["X-Fclaude-Target-Port"] = str(orig_port)
        req.headers["X-Fclaude-Fingerprint"] = fp

        req.scheme = "http"
        req.host = "127.0.0.1"
        req.port = RELAY_PORT
        req.host_header = orig_host

    def responseheaders(self, flow: http.HTTPFlow) -> None:
        if not flow.response or not flow.metadata.get("utls_fingerprint"):
            return

        resp = flow.response
        up_proto = resp.headers.pop("X-Fclaude-Upstream-Proto", None)
        up_alpn = resp.headers.pop("X-Fclaude-Upstream-Alpn", None)
        if up_proto:
            flow.metadata["upstream_http_version"] = up_proto
        if up_alpn:
            flow.metadata["upstream_alpn"] = up_alpn

        ctype = (resp.headers.get("content-type") or "").lower()
        if "text/event-stream" in ctype:
            resp.stream = True
