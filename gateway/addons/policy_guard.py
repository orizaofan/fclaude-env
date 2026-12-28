"""Addon 1: Outbound domain allowlist/blocklist policy guard (hot-reloaded)."""

from __future__ import annotations

from mitmproxy import http

from common import get_profile, match_host, write_audit


class PolicyGuard:
    def request(self, flow: http.HTTPFlow) -> None:
        if flow.response is not None:
            return
        profile = get_profile()
        net_policy = profile.get("network_policy") or {}
        mode = str(net_policy.get("mode", "observe")).lower()
        allow_domains = list(net_policy.get("allow_domains") or [])
        block_domains = list(net_policy.get("block_domains") or [])
        telemetry_hosts = list((profile.get("telemetry") or {}).get("hosts") or [])

        host = flow.request.pretty_host

        if match_host(host, block_domains):
            flow.metadata["fclaude_action"] = "blocked_denylist"
            flow.response = http.Response.make(
                403,
                b'{"error":"blocked_by_fclaude_policy","reason":"denylist"}',
                {"Content-Type": "application/json"},
            )
            write_audit(
                {
                    "kind": "policy_block",
                    "reason": "denylist",
                    "method": flow.request.method,
                    "host": host,
                    "flow_id": flow.id,
                }
            )
            return

        if mode == "strict":
            effective_allow = allow_domains + telemetry_hosts
            if not match_host(host, effective_allow):
                flow.metadata["fclaude_action"] = "blocked_strict"
                flow.response = http.Response.make(
                    403,
                    b'{"error":"blocked_by_fclaude_policy","reason":"not_in_allowlist"}',
                    {"Content-Type": "application/json"},
                )
                write_audit(
                    {
                        "kind": "policy_block",
                        "reason": "strict_allowlist",
                        "method": flow.request.method,
                        "host": host,
                        "flow_id": flow.id,
                    }
                )
                return

        flow.metadata["fclaude_action"] = "allow"
