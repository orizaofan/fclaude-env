#!/usr/bin/env python3
"""Convert a 3x-ui VLESS URI (or a supported proxy URI) into an Xray-core JSON config.

Supports common 3x-ui VLESS configurations:
  - security: reality (pbk, sid, sni, fp, spx), tls (sni, alpn, fp, allowInsecure), none
  - type: tcp, raw, ws, grpc, xhttp, splithttp, httpupgrade
  - flow: xtls-rprx-vision (etc.)
"""

from __future__ import annotations

import base64
import ipaddress
import json
import socket
import os
import sys
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse


def _first(qs: dict[str, list[str]], key: str, default: str = "") -> str:
    vals = qs.get(key)
    return vals[0] if vals else default


def build_vless_outbound(uri: str) -> dict[str, Any]:
    parsed = urlparse(uri)
    if parsed.scheme.lower() != "vless":
        raise ValueError(f"Expected vless:// URI, got scheme {parsed.scheme!r}")

    uuid = unquote(parsed.username or "")
    host = parsed.hostname
    port = parsed.port if parsed.port is not None else 443
    if not uuid or not host:
        raise ValueError("Invalid VLESS URI: missing UUID or host")

    qs = parse_qs(parsed.query, keep_blank_values=True)
    encryption = _first(qs, "encryption", "none") or "none"
    flow = _first(qs, "flow", "")
    security = _first(qs, "security", "none").lower() or "none"
    net_type = _first(qs, "type", "tcp").lower() or "tcp"
    if net_type == "raw":
        net_type = "tcp"

    user_obj: dict[str, Any] = {
        "id": uuid,
        "encryption": encryption,
    }
    if flow:
        user_obj["flow"] = flow

    stream_settings: dict[str, Any] = {
        "network": net_type,
        "security": security,
    }

    sni = _first(qs, "sni") or _first(qs, "host") or host
    fp = _first(qs, "fp", "chrome")

    if security == "reality":
        pbk = _first(qs, "pbk")
        if not pbk:
            raise ValueError("VLESS Reality URI missing 'pbk' (publicKey)")
        stream_settings["realitySettings"] = {
            "serverName": sni,
            "fingerprint": fp,
            "publicKey": pbk,
            "shortId": _first(qs, "sid", ""),
            "spiderX": _first(qs, "spx", "/"),
        }
    elif security == "tls":
        alpn_raw = _first(qs, "alpn", "")
        tls_cfg: dict[str, Any] = {
            "serverName": sni,
            "fingerprint": fp,
            "allowInsecure": _first(qs, "allowInsecure", "0") in ("1", "true", "True"),
        }
        if alpn_raw:
            tls_cfg["alpn"] = [a.strip() for a in alpn_raw.split(",") if a.strip()]
        stream_settings["tlsSettings"] = tls_cfg

    if net_type == "ws":
        ws_cfg: dict[str, Any] = {"path": _first(qs, "path", "/")}
        ws_host = _first(qs, "host", "")
        if ws_host:
            ws_cfg["headers"] = {"Host": ws_host}
        stream_settings["wsSettings"] = ws_cfg
    elif net_type == "grpc":
        stream_settings["grpcSettings"] = {
            "serviceName": _first(qs, "serviceName", ""),
            "multiMode": _first(qs, "mode", "") == "multi",
        }
    elif net_type in ("xhttp", "splithttp"):
        stream_settings["network"] = "xhttp"
        xhttp_cfg: dict[str, Any] = {
            "path": _first(qs, "path", "/"),
            "mode": _first(qs, "mode", "auto"),
        }
        xh_host = _first(qs, "host", "")
        if xh_host:
            xhttp_cfg["host"] = xh_host
        stream_settings["xhttpSettings"] = xhttp_cfg
    elif net_type == "httpupgrade":
        hu_cfg: dict[str, Any] = {"path": _first(qs, "path", "/")}
        hu_host = _first(qs, "host", "")
        if hu_host:
            hu_cfg["host"] = hu_host
        stream_settings["httpupgradeSettings"] = hu_cfg
    elif net_type == "tcp":
        header_type = _first(qs, "headerType", "none")
        if header_type == "http":
            stream_settings["tcpSettings"] = {
                "header": {
                    "type": "http",
                    "request": {
                        "path": [_first(qs, "path", "/")],
                        "headers": {
                            "Host": [_first(qs, "host", sni)],
                        },
                    },
                }
            }

    return {
        "tag": "proxy",
        "protocol": "vless",
        "settings": {
            "vnext": [
                {
                    "address": host,
                    "port": port,
                    "users": [user_obj],
                }
            ]
        },
        "streamSettings": stream_settings,
    }


def _b64decode_relaxed(s: str) -> str:
    raw = unquote(s).strip()
    pad = (-len(raw)) % 4
    raw += "=" * pad
    try:
        return base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8")
    except Exception:
        return base64.b64decode(raw.encode("ascii")).decode("utf-8")


def build_shadowsocks_outbound(uri: str) -> dict[str, Any]:
    """Parse ss:// URI (both SIP002 and legacy full-base64, including SS-2022 PSK:PSK)."""
    parsed = urlparse(uri)
    if parsed.scheme.lower() != "ss":
        raise ValueError(f"Expected ss:// URI, got scheme {parsed.scheme!r}")

    netloc = parsed.netloc
    if "@" in netloc:
        # SIP002: ss://<base64(method:password)>@host:port or plain method:password@host:port
        userinfo_raw, hostport = netloc.rsplit("@", 1)
        userinfo = unquote(userinfo_raw)
        if ":" not in userinfo:
            userinfo = _b64decode_relaxed(userinfo)
    else:
        # Legacy: ss://<base64(method:password@host:port)>
        decoded = _b64decode_relaxed(netloc)
        if "@" not in decoded:
            raise ValueError("Invalid legacy ss:// URI: missing '@' after base64 decode")
        userinfo, hostport = decoded.rsplit("@", 1)

    if ":" not in userinfo or ":" not in hostport:
        raise ValueError("Invalid ss:// URI: missing method:password or host:port")

    # Split on FIRST colon only — SS-2022 multi-user passwords contain ':' (serverPSK:userPSK)
    method, password = userinfo.split(":", 1)
    host, port_str = hostport.rsplit(":", 1)
    host = host.strip("[]")
    port = int(port_str)

    return {
        "tag": "proxy",
        "protocol": "shadowsocks",
        "settings": {
            "servers": [
                {
                    "address": host,
                    "port": port,
                    "method": method,
                    "password": password,
                }
            ]
        },
    }


def build_socks_outbound(uri: str) -> dict[str, Any]:
    parsed = urlparse(uri)
    server: dict[str, Any] = {
        "address": parsed.hostname,
        "port": parsed.port if parsed.port is not None else 1080,
    }
    if parsed.username:
        server["users"] = [
            {
                "user": unquote(parsed.username),
                "pass": unquote(parsed.password or ""),
            }
        ]
    return {
        "tag": "proxy",
        "protocol": "socks",
        "settings": {"servers": [server]},
    }


def build_http_outbound(uri: str) -> dict[str, Any]:
    parsed = urlparse(uri)
    server: dict[str, Any] = {
        "address": parsed.hostname,
        "port": parsed.port if parsed.port is not None else (443 if parsed.scheme == "https" else 8080),
    }
    if parsed.username:
        server["users"] = [
            {
                "user": unquote(parsed.username),
                "pass": unquote(parsed.password or ""),
            }
        ]
    result = {
        "tag": "proxy",
        "protocol": "http",
        "settings": {"servers": [server]},
    }

    if parsed.scheme == "https":
        result["streamSettings"] = {"security": "tls", "tlsSettings": {"serverName": parsed.hostname}}
    return result


def proxy_endpoint(outbound: dict[str, Any]) -> dict[str, Any]:
    field = "vnext" if outbound["protocol"] == "vless" else "servers"
    return outbound["settings"][field][0]


def _parse_single_outbound(uri_raw: str, tag: str) -> dict[str, Any]:
    uri = (uri_raw or "").strip()
    if not uri or uri.lower() == "direct" or any(c.isspace() for c in uri):
        raise ValueError("An explicit proxy URI is required")
    if uri.startswith("vless://"):
        ob = build_vless_outbound(uri)
    elif uri.startswith("ss://"):
        ob = build_shadowsocks_outbound(uri)
    elif uri.startswith(("socks://", "socks5://", "socks5h://")):
        ob = build_socks_outbound(uri)
    elif uri.startswith(("http://", "https://")):
        ob = build_http_outbound(uri)
    else:
        raise ValueError("Unsupported proxy scheme")

    ob["tag"] = tag
    endpoint = proxy_endpoint(ob)
    if not endpoint.get("address") or not 1 <= endpoint["port"] <= 65535:
        raise ValueError("Invalid proxy address or port")
    if ob["protocol"] == "shadowsocks" and not (endpoint["method"] and endpoint["password"]):
        raise ValueError("Incomplete proxy credentials")
    return ob


def build_xray_config(
    upstream_uri: str,
    dns_server: str = "1.1.1.1",
    transit_uri: str = "",
) -> dict[str, Any]:
    primary_outbound = _parse_single_outbound(upstream_uri, tag="proxy")
    outbounds: list[dict[str, Any]] = [primary_outbound]

    if transit_uri is not None and str(transit_uri).strip() != "":
        transit_outbound = _parse_single_outbound(str(transit_uri), tag="transit")
        stream = primary_outbound.setdefault("streamSettings", {})
        sockopt = stream.setdefault("sockopt", {})
        sockopt["dialerProxy"] = "transit"
        outbounds.append(transit_outbound)

    outbounds.append(
        {
            "tag": "block",
            "protocol": "blackhole",
            "settings": {},
        }
    )

    return {
        "log": {
            "loglevel": os.environ.get("XRAY_LOG_LEVEL", "warning"),
        },
        "inbounds": [
            {
                "tag": "transparent-in",
                "listen": "127.0.0.1",
                "port": 12345,
                "protocol": "dokodemo-door",
                "settings": {
                    "network": "tcp",
                    "followRedirect": True,
                },
                "sniffing": {
                    "enabled": True,
                    "destOverride": ["http", "tls"],
                    "routeOnly": False,
                },
            },
            {
                "tag": "socks-in",
                "listen": "127.0.0.1",
                "port": 10808,
                "protocol": "socks",
                "settings": {
                    "auth": "noauth",
                    "udp": False,
                },
            },
        ],
        "outbounds": outbounds,
        "routing": {
            "domainStrategy": "AsIs",
            "rules": [
                {
                    "type": "field",
                    "ip": [
                        "127.0.0.0/8",
                        "10.0.0.0/8",
                        "172.16.0.0/12",
                        "192.168.0.0/16",
                        "169.254.0.0/16",
                        "fc00::/7",
                        "fe80::/10",
                        "::1/128",
                    ],
                    "outboundTag": "block",
                },
                {
                    "type": "field",
                    "inboundTag": ["transparent-in", "socks-in"],
                    "outboundTag": "proxy",
                },
            ],
        },
        "dns": {
            "servers": [dns_server],
            "queryStrategy": "UseIPv4",
        },
    }


def configured_proxy(profile: dict[str, Any]) -> dict[str, Any]:
    upstream = profile.get("upstream") or {}
    # An explicit empty override is an error, even if a profile has a URI.
    uri = os.environ.get("FCLAUDE_UPSTREAM_URI", upstream.get("uri"))
    transit = os.environ.get("FCLAUDE_TRANSIT_URI", upstream.get("transit_uri") or "")
    dns = os.environ.get("FCLAUDE_DNS_SERVER") or upstream.get("dns_server") or "1.1.1.1"
    return build_xray_config(uri, dns_server=dns, transit_uri=transit)


def _validate_non_local_ip(addr_str: str) -> ipaddress.IPv4Address:
    addr = ipaddress.IPv4Address(addr_str)
    if addr.is_loopback or addr.is_unspecified or addr.is_multicast or addr.is_link_local:
        raise ValueError("Invalid proxy endpoint")
    return addr


def pin_proxy(cfg: dict[str, Any]) -> tuple[str, int]:
    # In a two-hop chain (`gateway -> transit -> proxy`), Xray only opens a wire socket
    # directly to `transit` and dials `proxy` inside that tunnel. Pin the wire entry hop.
    wire_ob = next((ob for ob in cfg["outbounds"] if ob.get("tag") == "transit"), cfg["outbounds"][0])
    if wire_ob is not cfg["outbounds"][0]:
        landing_host = proxy_endpoint(cfg["outbounds"][0])["address"]
        try:
            _validate_non_local_ip(landing_host)
        except ipaddress.AddressValueError:
            pass
    endpoint = proxy_endpoint(wire_ob)
    port = endpoint["port"]
    answers = socket.getaddrinfo(endpoint["address"], port, socket.AF_INET, socket.SOCK_STREAM)
    addr = _validate_non_local_ip(answers[0][4][0])
    endpoint["address"] = str(addr)
    return str(addr), port


def main() -> None:
    import yaml

    if len(sys.argv) != 2:
        sys.exit("Expected output path")
    os.umask(0o077)
    try:
        with open(os.environ.get("FCLAUDE_PROFILE_PATH", "/etc/fclaude/profile.yaml")) as f:
            cfg = configured_proxy(yaml.safe_load(f) or {})
        address, port = pin_proxy(cfg)
        with open(sys.argv[1], "w", encoding="utf-8") as f:
            json.dump(cfg, f)
    except Exception:
        sys.exit("[gateway] Invalid or unresolved upstream. Refusing to start.")
    # Only the numeric endpoint goes to the entrypoint via a private pipe.
    print(address, port)


if __name__ == "__main__":
    main()
