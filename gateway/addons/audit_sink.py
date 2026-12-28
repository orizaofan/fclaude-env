"""Gateway-local HTTP metadata. Never capture request bodies or header values."""

from __future__ import annotations

from mitmproxy import http

from common import write_audit


def _record(flow: http.HTTPFlow, kind: str) -> dict:
    req = flow.request
    # Only label known application routes. Other paths can contain secrets.
    path = req.path.partition("?")[0]
    route = path if path in {"/", "/v1/messages", "/v1/responses", "/v1/models"} else "<redacted>"
    scheme = flow.metadata.get("orig_scheme", req.scheme)
    host = flow.metadata.get("orig_host", req.pretty_host)
    port = flow.metadata.get("orig_port", req.port)
    http_ver = flow.metadata.get("upstream_http_version", req.http_version)
    rec = {
        "kind": kind,
        "flow_id": flow.id,
        "scope": "gateway",
        "action": flow.metadata.get("fclaude_action", "unknown"),
        "block_reason": flow.metadata.get("block_reason"),
        "cred_injected": bool(flow.metadata.get("fclaude_cred_injected", False)),
        "method": req.method,
        "scheme": scheme,
        "host": host,
        "port": port,
        "path": route,
        "http_version": http_ver,
        "req_bytes": len(req.raw_content or b""),
        "incoming_headers": flow.metadata.get("incoming_headers", []),
        "req_headers": {
            k.lower(): "<redacted>"
            for k in req.headers
            if not k.lower().startswith("x-fclaude-")
        },
    }
    if flow.metadata.get("utls_fingerprint"):
        rec["utls"] = flow.metadata["utls_fingerprint"]
    return rec


class AuditSink:
    def response(self, flow: http.HTTPFlow) -> None:
        resp = flow.response
        write_audit({
            **_record(flow, "http"),
            "status": resp.status_code if resp else None,
            "resp_bytes": len(resp.raw_content or b"") if resp else 0,
        })

    def error(self, flow: http.HTTPFlow) -> None:
        # Transport error messages can include request URLs and addresses.
        write_audit(_record(flow, "http_error"))
