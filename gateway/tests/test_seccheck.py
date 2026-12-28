"""Unit tests for host-side gVisor seccheck decoder, redaction, and behavioral circuit-breaker."""

from __future__ import annotations

from pathlib import Path
import struct
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from seccheck_sink import BehaviorGuard, decode_point  # noqa: E402


def _proto_bytes(field_num: int, data: bytes) -> bytes:
    tag = (field_num << 3) | 2
    assert len(data) < 128
    return bytes([tag, len(data)]) + data


def _proto_varint(field_num: int, val: int) -> bytes:
    tag = (field_num << 3) | 0
    out = bytearray([tag])
    while True:
        b = val & 0x7F
        val >>= 7
        if val:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


class SeccheckTests(unittest.TestCase):
    def test_decode_execve_and_redact_secret_argv(self):
        ctx = _proto_varint(2, 42) + _proto_bytes(8, b"/workspace") + _proto_bytes(9, b"bash")
        payload = (
            _proto_bytes(1, ctx)
            + _proto_bytes(2, b"/usr/bin/env")
            + _proto_bytes(3, b"env")
            + _proto_bytes(3, b"ANTHROPIC_API_KEY=sk-secret-value")
            + _proto_bytes(3, b"LANG=en_US.UTF-8")
        )
        ev = decode_point(3, 0, payload)
        self.assertEqual(ev["kind"], "sentry/execve")
        self.assertEqual(ev["tid"], 42)
        self.assertEqual(ev["cwd"], "/workspace")
        self.assertEqual(ev["binary"], "/usr/bin/env")
        self.assertEqual(ev["argv"], ["env", "ANTHROPIC_API_KEY=<redacted>", "LANG=en_US.UTF-8"])

    def test_circuit_breaker_blocked_binary_and_exec_storm(self):
        actions: list[tuple[str, str]] = []
        with tempfile.TemporaryDirectory() as d:
            prof = Path(d) / "profile.yaml"
            prof.write_text(
                yaml.safe_dump(
                    {
                        "behavior_policy": {
                            "on_violation": "pause",
                            "blocked_binaries": ["nmap", "nsenter"],
                            "max_exec_per_5s": 3,
                            "alert_private_connect": True,
                        }
                    }
                )
            )
            guard = BehaviorGuard(
                profile_path=prof,
                container_name="sb-test",
                action_runner=lambda act, c: actions.append((act, c)),
            )

            # 1. Blocked binary immediately triggers docker pause
            v1 = guard.evaluate({"ts": 100.0, "kind": "sentry/execve", "binary": "/usr/bin/nmap", "argv": ["nmap"]})
            self.assertIsNotNone(v1)
            self.assertEqual(v1["reason"], "blocked_binary:nmap")
            self.assertEqual(v1["action"], "pause")
            self.assertEqual(actions, [("pause", "sb-test")])

            # 2. Exec storm triggers after >3 execs within 5s (after 3s cooldown)
            for t in (110.0, 110.2, 110.4):
                self.assertIsNone(
                    guard.evaluate({"ts": t, "kind": "sentry/execve", "binary": "/usr/bin/echo", "argv": ["echo"]})
                )
            v2 = guard.evaluate({"ts": 110.6, "kind": "sentry/execve", "binary": "/usr/bin/echo", "argv": ["echo"]})
            self.assertIsNotNone(v2)
            self.assertTrue(v2["reason"].startswith("exec_storm:"))
            self.assertEqual(len(actions), 2)

            # 3. Gateway DNS 10.200.10.2:53 is allowed, RFC1918 scan alerts
            self.assertIsNone(guard.evaluate({"ts": 120.0, "kind": "syscall/connect", "addr": "10.200.10.2:53"}))
            v3 = guard.evaluate({"ts": 120.1, "kind": "syscall/connect", "addr": "192.168.1.1:22"})
            self.assertIsNotNone(v3)
            self.assertEqual(v3["reason"], "private_connect:192.168.1.1:22")
            self.assertEqual(v3["action"], "alert")

    def test_decode_ipv4_sockaddr(self):
        sockaddr = struct.pack("<H", 2) + struct.pack("!H", 443) + bytes([1, 1, 1, 1]) + b"\x00" * 8
        ev = decode_point(10, 0, _proto_bytes(4, sockaddr))
        self.assertEqual(ev["kind"], "syscall/connect")
        self.assertEqual(ev["addr"], "1.1.1.1:443")


if __name__ == "__main__":
    unittest.main(verbosity=2)
