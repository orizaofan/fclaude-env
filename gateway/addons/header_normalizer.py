"""Addon 3: Normalize HTTP headers to match profile & strip proxy leaks."""

from __future__ import annotations

from mitmproxy import http

from common import get_profile

PROXY_LEAK_HEADERS = (
    "Via",
    "X-Forwarded-For",
    "X-Forwarded-Host",
    "X-Forwarded-Proto",
    "Forwarded",
    "Proxy-Connection",
    "Proxy-Authorization",
)


class HeaderNormalizer:
    def request(self, flow: http.HTTPFlow) -> None:
        if flow.response is not None:
            return

        profile = get_profile()
        region = profile.get("region") or {}
        accept_lang = region.get("accept_language")

        for hdr in PROXY_LEAK_HEADERS:
            if hdr in flow.request.headers:
                del flow.request.headers[hdr]

        if accept_lang and "Accept-Language" in flow.request.headers:
            flow.request.headers["Accept-Language"] = str(accept_lang)
