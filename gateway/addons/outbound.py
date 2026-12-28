"""Limit credential-bearing requests and uploads to explicitly trusted HTTPS origins."""

from __future__ import annotations

from mitmproxy import http

from common import get_profile, write_audit

CREDENTIAL_HEADERS = {
    "authorization", "proxy-authorization", "cookie", "x-api-key",
    "api-key", "x-auth-token", "x-access-token", "x-amz-security-token",
}
CREDENTIAL_PARAMS = {
    "access_token", "refresh_token", "token", "api_key", "apikey", "auth",
    "authorization", "password", "client_secret", "id_token", "x_amz_signature",
}


def trusted_origin(flow: http.HTTPFlow, hosts: list[str]) -> bool:
    req = flow.request
    if req.scheme != "https" or req.port != 443 or not isinstance(hosts, list):
        return False
    name = req.pretty_host.lower().rstrip(".")
    sni = (flow.client_conn.sni or "").lower().rstrip(".")
    return bool(name) and sni == name and name in {
        h.lower().rstrip(".") for h in hosts if isinstance(h, str)
    }


class OutboundGuard:
    def requestheaders(self, flow: http.HTTPFlow) -> None:
        req = flow.request
        flow.metadata["incoming_headers"] = sorted({k.lower() for k in req.headers})
        policy = get_profile().get("network_policy")
        if not isinstance(policy, dict):
            policy = {"sensitive_hosts": []}
        if "sensitive_hosts" not in policy:
            return
        if trusted_origin(flow, policy["sensitive_hosts"]):
            return
        # Keep the decision for the entire request, including HTTP/2 DATA
        # frames without a Content-Length. Do not stream an unchecked body.
        flow.metadata["restricted_origin"] = True
        req.stream = False
        self._check(flow)

    def request(self, flow: http.HTTPFlow) -> None:
        if flow.metadata.get("restricted_origin") and flow.response is None:
            self._check(flow)

    def _check(self, flow: http.HTTPFlow) -> None:
        req = flow.request
        if CREDENTIAL_HEADERS.intersection(k.lower() for k in req.headers):
            reason = "credential_header"
        elif CREDENTIAL_PARAMS.intersection(k.lower().replace("-", "_") for k in req.query):
            reason = "credential_query"
        elif (
            req.raw_content
            or req.headers.get("content-length", "0") != "0"
            or "transfer-encoding" in req.headers
        ):
            reason = "unapproved_body"
        else:
            return
        flow.metadata["fclaude_action"] = "blocked_sensitive"
        flow.metadata["block_reason"] = reason
        flow.response = http.Response.make(
            403, b'{"error":"unapproved_sensitive_destination"}',
            {"Content-Type": "application/json", "Cache-Control": "no-store"},
        )
        write_audit({"kind": "policy_block", "flow_id": flow.id, "reason": reason,
                     "host": req.pretty_host, "method": req.method})
