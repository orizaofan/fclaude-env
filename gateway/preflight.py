#!/usr/bin/env python3
"""Pre-flight upstream GeoIP / consistency check executed inside gateway."""

from __future__ import annotations

import json
import os
import sys
import http.client
import ssl

import socks
import yaml

PROFILE_PATH = os.environ.get("FCLAUDE_PROFILE_PATH", "/etc/fclaude/profile.yaml")


def fetch_geoip() -> dict:
    # Resolve the service name through Xray. No process-wide socket patch or
    # environment proxy discovery, and no automatic redirects or reconnects.
    host = "ipinfo.io"
    with socks.socksocket() as stream:
        stream.set_proxy(socks.SOCKS5, "127.0.0.1", 10808, rdns=True)
        stream.settimeout(10)
        stream.connect((host, 443))
        with ssl.create_default_context().wrap_socket(stream, server_hostname=host) as tls:
            tls.sendall(b"GET /json HTTP/1.1\r\nHost: ipinfo.io\r\nAccept: application/json\r\n"
                        b"User-Agent: curl/8.5.0\r\nConnection: close\r\n\r\n")
            with http.client.HTTPResponse(tls) as response:
                response.begin()
                if response.status != 200:
                    raise ValueError("Upstream check failed")
                data = json.loads(response.read(65536))
                if not isinstance(data, dict) or not data.get("ip") or data.get("error"):
                    raise ValueError("Invalid upstream response")
                return data


def main() -> None:
    with open(PROFILE_PATH, "r", encoding="utf-8") as f:
        profile = yaml.safe_load(f) or {}

    region = profile.get("region") or {}
    expected_country = str(region.get("expected_country", "")).upper()
    expected_tz = str(region.get("timezone", ""))
    strict = bool(region.get("strict_geo_check", False))

    try:
        info = fetch_geoip()
    except Exception:
        sys.exit("[preflight] Proxy connectivity validation failed. Network remains closed.")

    mismatch = (
        (expected_country and expected_country != str(info.get("country", "")).upper())
        or (expected_tz and expected_tz != info.get("timezone"))
    )
    if mismatch and strict:
        sys.exit("[preflight] Required region check failed. Network remains closed.")
    if mismatch:
        print("[preflight] Warning: optional region check did not match.")
    print("[preflight] Proxy connectivity verified.")


if __name__ == "__main__":
    main()
