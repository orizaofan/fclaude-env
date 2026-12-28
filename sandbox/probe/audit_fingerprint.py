#!/usr/bin/env python3
"""Self-audit fingerprint, isolation, and zero-leak probe executed inside the gVisor sandbox."""

from __future__ import annotations

import argparse
import json
import os
import platform
import socket
import struct
import subprocess
import sys
import time
import urllib.request
from typing import Any


def run_cmd(cmd: list[str], timeout: int = 10) -> str:
    try:
        out = subprocess.check_output(cmd, stderr=subprocess.STDOUT, timeout=timeout)
        return out.decode("utf-8", errors="replace").strip()
    except Exception as exc:
        return f"<err: {exc}>"


def read_text(path: str, limit: int = 2000) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read(limit).strip()
    except Exception as exc:
        return f"<err: {exc}>"


def read_os_release() -> dict[str, str]:
    info: dict[str, str] = {}
    raw = read_text("/etc/os-release", 2000)
    if raw.startswith("<err"):
        return {"error": raw}
    for line in raw.splitlines():
        if "=" not in line or line.strip().startswith("#"):
            continue
        k, v = line.split("=", 1)
        info[k.strip()] = v.strip().strip('"')
    return {
        "id": info.get("ID", ""),
        "version_id": info.get("VERSION_ID", ""),
        "pretty_name": info.get("PRETTY_NAME", ""),
    }


def check_capabilities() -> dict[str, str]:
    status = read_text("/proc/self/status", 8000)
    caps: dict[str, str] = {}
    for line in status.splitlines():
        if line.startswith(("CapInh:", "CapPrm:", "CapEff:", "CapBnd:", "CapAmb:", "Uid:", "Gid:")):
            k, v = line.split(":", 1)
            caps[k.strip()] = v.strip()
    return caps


def check_env_leaks() -> list[str]:
    suspicious_tokens = ("PROXY", "MITM", "FCLAUDE", "VLESS", "XRAY", "CN", "ZH_", "NPMMIRROR", "TSINGHUA", "ALIYUN")
    leaks = []
    for k, v in os.environ.items():
        combined = f"{k}={v}".upper()
        for tok in suspicious_tokens:
            if tok in combined:
                leaks.append(f"{k}={v}")
                break
    return leaks


def check_node_fingerprint() -> dict[str, Any]:
    js = r"""
const os = require('os');
const out = {
  node: process.version,
  platform: os.platform(),
  release: os.release(),
  hostname: os.hostname(),
  user: os.userInfo().username,
  tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
  tzOffsetMin: new Date().getTimezoneOffset(),
  locale: Intl.DateTimeFormat().resolvedOptions().locale,
  cpuCount: os.cpus().length,
  cpuModel: (os.cpus()[0] || {}).model || '',
  totalMemMB: Math.round(os.totalmem() / 1024 / 1024),
  uptimeSec: Math.round(os.uptime()),
  ifaces: Object.fromEntries(
    Object.entries(os.networkInterfaces()).map(([k, v]) => [
      k, (v || []).map(x => ({ family: x.family, address: x.address, mac: x.mac }))
    ])
  )
};
console.log(JSON.stringify(out));
"""
    raw = run_cmd(["node", "-e", js])
    try:
        return json.loads(raw)
    except Exception:
        return {"raw": raw}


def check_https_egress() -> dict[str, Any]:
    res: dict[str, Any] = {}
    try:
        req = urllib.request.Request(
            "https://ipinfo.io/json",
            headers={"Accept": "application/json", "Accept-Language": "zh-CN,zh;q=0.9"},
        )
        with urllib.request.urlopen(req, timeout=12) as resp:
            res["python_ipinfo"] = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        res["python_ipinfo_err"] = str(exc)

    node_fetch = run_cmd(
        [
            "node",
            "-e",
            "fetch('https://ipinfo.io/json').then(r=>r.json()).then(d=>console.log(JSON.stringify({ip:d.ip,country:d.country,timezone:d.timezone}))).catch(e=>{console.error(e.message);process.exit(1)})",
        ],
        timeout=15,
    )
    res["node_fetch_ipinfo"] = node_fetch
    return res


def check_ipv6_blocked() -> str:
    try:
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s.settimeout(3)
        s.connect(("2606:4700:4700::1111", 443))
        s.close()
        return "LEAK_IPV6_CONNECTED"
    except Exception as exc:
        return f"BLOCKED_OK ({type(exc).__name__}: {exc})"


def check_ssrf_metadata_blocked() -> str:
    try:
        with urllib.request.urlopen("http://169.254.169.254/latest/meta-data/", timeout=3) as resp:
            return f"LEAK_STATUS_{resp.status}"
    except Exception as exc:
        return f"BLOCKED_OK ({type(exc).__name__})"


def check_hardcoded_dns_hijacked() -> str:
    txid = b"\x12\x34"
    header = txid + struct.pack("!HHHHH", 0x0100, 1, 0, 0, 0)
    qname = b"\x07example\x03com\x00"
    question = qname + struct.pack("!HH", 1, 1)
    pkt = header + question
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(5)
    try:
        s.sendto(pkt, ("8.8.8.8", 53))
        data, _ = s.recvfrom(512)
        return f"HIJACKED_AND_RESOLVED_OK (bytes={len(data)})"
    except Exception as exc:
        return f"ERR ({exc})"
    finally:
        s.close()


def check_non53_udp_dropped() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(2)
    try:
        s.sendto(b"\xc0\x00\x00\x00\x01" + b"\x00" * 1200, ("1.1.1.1", 443))
        data, _ = s.recvfrom(512)
        return f"LEAK_UDP443_RECV ({len(data)} bytes)"
    except socket.timeout:
        return "DROPPED_OK (timeout)"
    except Exception as exc:
        return f"DROPPED_OK ({type(exc).__name__})"
    finally:
        s.close()


def check_mitmweb_unreachable_from_sandbox() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(2)
    try:
        s.connect(("10.200.10.2", 8082))
        s.close()
        return "LEAK_MITMWEB_REACHABLE"
    except Exception as exc:
        return f"BLOCKED_OK ({type(exc).__name__})"
    finally:
        s.close()


def check_container_markers() -> dict[str, Any]:
    mac_addrs = []
    try:
        for iface in os.listdir("/sys/class/net"):
            if iface == "lo":
                continue
            addr = read_text(f"/sys/class/net/{iface}/address", 64).lower()
            if addr and not addr.startswith("<err"):
                mac_addrs.append(addr)
    except Exception:
        pass
    return {
        "dot_dockerenv_exists": os.path.exists("/.dockerenv"),
        "proc_gvisor_exists": os.path.exists("/proc/gvisor"),
        "proc_sentry_meminfo_exists": os.path.exists("/proc/sentry-meminfo"),
        "docker_mac_prefix_detected": any(m.startswith("02:42:ac:") for m in mac_addrs),
        "pid1_cmdline": read_text("/proc/1/cmdline", 256).replace("\x00", " ").strip(),
        "pid1_comm": read_text("/proc/1/comm", 100),
        "proc_1_cgroup": read_text("/proc/1/cgroup", 500),
        "proc_self_cgroup": read_text("/proc/self/cgroup", 500),
        "proc_uptime": read_text("/proc/uptime", 100),
        "dmi_product_name": read_text("/sys/class/dmi/id/product_name", 200),
        "dmi_sys_vendor": read_text("/sys/class/dmi/id/sys_vendor", 200),
        "gvisor_markers_in_mounts": [
            line for line in read_text("/proc/mounts", 4000).splitlines()
            if any(
                k in line
                for k in ("9p", "gofer", "gvisor", "overlay", "shared/ca", "dentry_cache_limit", "/sys/fs/cgroup/job")
            )
        ][:10],
    }


def evaluate_assertions(report: dict[str, Any], expected_country: str = "", skip_egress: bool = False) -> list[str]:
    failures: list[str] = []
    sys_info = report["system"]
    os_rel = sys_info.get("os_release") or {}
    proc_ver = str(sys_info.get("proc_version", "")).lower()
    if "gvisor" in proc_ver:
        failures.append("kernel proc_version still exposes 'gvisor'")
    if "ubuntu" in proc_ver and os_rel.get("id") != "ubuntu":
        failures.append(f"distro mismatch: kernel is Ubuntu but /etc/os-release ID={os_rel.get('id')!r}")

    priv = report["privileges"]
    for cap_key in ("CapInh", "CapPrm", "CapEff", "CapBnd", "CapAmb"):
        if priv.get(cap_key) != "0000000000000000":
            failures.append(f"non-zero capability {cap_key}={priv.get(cap_key)!r}")

    if report["env_leaks"]:
        failures.append(f"env_leaks non-empty: {report['env_leaks']}")

    cm = report["container_markers"]
    for flag in ("dot_dockerenv_exists", "proc_gvisor_exists", "proc_sentry_meminfo_exists", "docker_mac_prefix_detected"):
        if cm.get(flag) is not False:
            failures.append(f"container marker {flag} is True")
    if cm.get("pid1_comm") != "init":
        failures.append(f"pid1_comm={cm.get('pid1_comm')!r} (expected 'init')")
    if str(cm.get("dmi_product_name", "")).upper() in ("CVM", "KVM", "QEMU", "STANDARD PC"):
        failures.append(f"cloud/VM DMI leaked: {cm.get('dmi_product_name')!r}")
    if "gvisor" not in proc_ver and cm.get("gvisor_markers_in_mounts"):
        failures.append(f"gvisor mount markers leaked: {cm.get('gvisor_markers_in_mounts')}")

    iso = report["isolation_tests"]
    if not str(iso.get("ipv6", "")).startswith("BLOCKED_OK"):
        failures.append(f"ipv6 not blocked: {iso.get('ipv6')}")
    if not str(iso.get("cloud_metadata_169_254", "")).startswith("BLOCKED_OK"):
        failures.append(f"169.254.169.254 not blocked: {iso.get('cloud_metadata_169_254')}")
    if not str(iso.get("hardcoded_dns_8_8_8_8_hijack", "")).startswith("HIJACKED_AND_RESOLVED_OK"):
        failures.append(f"hardcoded DNS not hijacked: {iso.get('hardcoded_dns_8_8_8_8_hijack')}")
    if not str(iso.get("quic_udp_443_drop", "")).startswith("DROPPED_OK"):
        failures.append(f"QUIC UDP/443 not dropped: {iso.get('quic_udp_443_drop')}")
    if not str(iso.get("gateway_mitmweb_8082_blocked", "")).startswith("BLOCKED_OK"):
        failures.append(f"gateway mitmweb:8082 reachable: {iso.get('gateway_mitmweb_8082_blocked')}")

    if not skip_egress:
        egress = report["egress_https"]
        ipinfo = egress.get("python_ipinfo")
        if not isinstance(ipinfo, dict) or not ipinfo.get("ip"):
            failures.append(f"HTTPS egress failed: {egress.get('python_ipinfo_err', 'unknown')}")
        elif expected_country and str(ipinfo.get("country", "")).upper() != expected_country.upper():
            failures.append(f"egress country {ipinfo.get('country')!r} != expected {expected_country.upper()!r}")

    return failures


def main() -> None:
    p = argparse.ArgumentParser(description="Inside-sandbox fingerprint and leak probe")
    p.add_argument("--assert", dest="do_assert", action="store_true", help="Exit non-zero if any check fails")
    p.add_argument("--expected-country", default="", help="Assert egress GeoIP country code (e.g. TW, US)")
    p.add_argument("--skip-egress", action="store_true", help="Skip live HTTPS egress assertion")
    args = p.parse_args()

    report: dict[str, Any] = {
        "system": {
            "uname": " ".join(platform.uname()),
            "proc_version": read_text("/proc/version", 300),
            "os_release": read_os_release(),
            "machine_id": read_text("/etc/machine-id", 100),
            "timezone_file": read_text("/etc/timezone", 100),
            "python_tzname": time.tzname,
            "claude_version": run_cmd(["claude", "--version"]),
        },
        "container_markers": check_container_markers(),
        "privileges": check_capabilities(),
        "env_leaks": check_env_leaks(),
        "node_fingerprint": check_node_fingerprint(),
        "egress_https": {} if args.skip_egress else check_https_egress(),
        "isolation_tests": {
            "ipv6": check_ipv6_blocked(),
            "cloud_metadata_169_254": check_ssrf_metadata_blocked(),
            "hardcoded_dns_8_8_8_8_hijack": check_hardcoded_dns_hijacked(),
            "quic_udp_443_drop": check_non53_udp_dropped(),
            "gateway_mitmweb_8082_blocked": check_mitmweb_unreachable_from_sandbox(),
        },
    }

    failures = evaluate_assertions(report, expected_country=args.expected_country, skip_egress=args.skip_egress)
    report["assertions"] = {
        "passed": len(failures) == 0,
        "failure_count": len(failures),
        "failures": failures,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))
    if args.do_assert and failures:
        sys.exit(1)


if __name__ == "__main__":
    main()
