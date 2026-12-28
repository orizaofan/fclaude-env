"""Addon 4: Credential proxy — inject real API keys strictly in gateway, never in sandbox."""

from __future__ import annotations

import os

from mitmproxy import http

from common import get_profile
from outbound import trusted_origin


class CredentialInjector:
    def request(self, flow: http.HTTPFlow) -> None:
        if flow.response is not None:
            return

        real_key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
        if not real_key:
            return

        profile = get_profile()
        creds = profile.get("credentials") or {}
        placeholder = str(creds.get("anthropic_placeholder", "")).strip()
        inject_hosts = list(creds.get("inject_hosts") or ["api.anthropic.com"])

        if not placeholder or not trusted_origin(flow, inject_hosts):
            return

        api_hdr = flow.request.headers.get("x-api-key", "")
        if api_hdr == placeholder:
            flow.request.headers["x-api-key"] = real_key
            flow.metadata["fclaude_cred_injected"] = True

        auth_hdr = flow.request.headers.get("authorization", "")
        if auth_hdr == f"Bearer {placeholder}":
            flow.request.headers["authorization"] = f"Bearer {real_key}"
            flow.metadata["fclaude_cred_injected"] = True
