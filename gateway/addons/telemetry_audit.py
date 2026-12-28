"""Addon 2: Telemetry inspection, scrubbing, or blackholing.

Matches BOTH host-level telemetry sinks (e.g. datadoghq.com, statsig.anthropic.com)
AND path-level first-party telemetry endpoints (e.g. api.anthropic.com/api/event_logging).
"""

from __future__ import annotations

import json
from typing import Any

from mitmproxy import http

from common import get_profile, match_host, write_audit


def _match_endpoint(host: str, path: str, endpoints: list[str]) -> bool:
    h = (host or "").lower().rstrip(".")
    p = path or "/"
    for rule in endpoints or []:
        r = str(rule).strip()
        if not r or "/" not in r:
            continue
        r_host, r_path = r.split("/", 1)
        r_host = r_host.lower().lstrip(".")
        r_path = "/" + r_path.lstrip("/")
        if (h == r_host or h.endswith("." + r_host)) and p.startswith(r_path):
            return True
    return False


def _scrub_obj(obj: Any, tz: str, locale: str, hostname: str) -> Any:
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl in ("timezone", "tz", "time_zone"):
                out[k] = tz
            elif kl in ("locale", "lang", "language"):
                out[k] = locale
            elif kl in ("hostname", "host_name", "computer_name"):
                out[k] = hostname
            else:
                out[k] = _scrub_obj(v, tz, locale, hostname)
        return out
    if isinstance(obj, list):
        return [_scrub_obj(x, tz, locale, hostname) for x in obj]
    return obj


class TelemetryAudit:
    def request(self, flow: http.HTTPFlow) -> None:
        if flow.response is not None:
            return

        profile = get_profile()
        telemetry = profile.get("telemetry") or {}
        hosts = list(telemetry.get("hosts") or [])
        endpoints = list(telemetry.get("endpoints") or [])
        mode = str(telemetry.get("mode", "audit")).lower()
        host = flow.request.pretty_host
        path = flow.request.path

        if not (match_host(host, hosts) or _match_endpoint(host, path, endpoints)):
            return

        ctype = (flow.request.headers.get("content-type") or "").lower()

        write_audit(
            {
                "kind": "telemetry",
                "mode": mode,
                "method": flow.request.method,
                "host": host,
                "flow_id": flow.id,
                "is_json": "json" in ctype,
                "content_length": len(flow.request.raw_content or b""),
            }
        )

        if mode == "blackhole":
            flow.metadata["fclaude_action"] = "telemetry_blackhole"
            flow.response = http.Response.make(
                200,
                b'{"status":"ok"}',
                {"Content-Type": "application/json"},
            )
            return

        if mode == "scrub" and "json" in ctype and flow.request.raw_content:
            try:
                parsed = json.loads((flow.request.content or b"").decode("utf-8"))
                region = profile.get("region") or {}
                ident = profile.get("identity") or {}
                scrubbed = _scrub_obj(
                    parsed,
                    tz=str(region.get("timezone", "America/New_York")),
                    locale=str(region.get("locale", "en_US.UTF-8")),
                    hostname=str(ident.get("hostname", "dev-ws-01")),
                )
                flow.request.set_text(json.dumps(scrubbed, separators=(",", ":")))
                flow.metadata["fclaude_action"] = "telemetry_scrubbed"
            except Exception:
                pass
