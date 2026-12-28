"""Offline checks for per-server egress. No SSH or live proxies."""
import base64
from pathlib import Path
import os
import socket
import sys
import subprocess
import tempfile
import unittest
from unittest.mock import patch, Mock
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "scripts"), str(ROOT / "gateway")]
import prism_network as net
import prism_wire as wire
import prism_hosts as hosts
import prism_picker as picker
import prism_xray as xray


class NetworkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for obj, name, value in [(net, "ROOT", self.root), (net, "SECRET", self.root / "upstream"),
                                 (hosts, "STORE", self.root)]:
            p = patch.object(obj, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.row = hosts.change("add", 0, alias="example")["servers"][0]

    def test_private_config_and_reject_invalid(self):
        for value in ("direct", "http://host:0", "https://user@host:1234",
                      "http://host:8080/path", "vless://a@example.invalid:443?security=none",
                      "socks5://host:88\n"):
            with self.assertRaises(ValueError):
                net.parse(value)
        for scheme in ("https", "http", "socks5", "socks5h"):
            net.configure(scheme + "://dev:p%40ss@example.invalid:8080")
            self.assertEqual(net.parse(net.read_config())[2], b"p@ss")
            self.assertEqual(net.SECRET.stat().st_mode & 0o777, 0o600)
        net.SECRET.chmod(0o640)
        with self.assertRaises(ValueError):
            net.read_config()

    def test_vless_pinned_schema(self):
        value = f"vless://{uuid.uuid4()}@example.invalid:443?"
        for query in ("security=tls&type=ws&path=%2Fdemo&host=example.invalid",
                      "security=reality&pbk=test&sid=aa&type=tcp", "security=tls&type=grpc"):
            conf = xray.outbound(value + query)
            self.assertNotIn("vnext", conf["settings"])
            self.assertEqual(conf["protocol"], "vless")
            self.assertEqual(conf["settings"]["address"], "example.invalid")
        with self.assertRaises(ValueError):
            xray.outbound(value + "security=tls&allowInsecure=true")

    def test_shadowsocks_2022_single_and_multi_user(self):
        for size in (16, 32):
            method = f"2022-blake3-aes-{size * 8}-gcm"
            for count in (1, 2):
                password = ":".join(base64.b64encode(os.urandom(size)).decode() for _ in range(count))
                field = base64.urlsafe_b64encode(f"{method}:{password}".encode()).decode().rstrip("=")
                value = f"ss://{field}@example.invalid:443#demo"
                self.assertIsNone(net.parse(value))
                item = xray.outbound(value)
                self.assertEqual(item["protocol"], "shadowsocks")
                self.assertEqual(item["settings"]["password"], password)
                self.assertNotIn("servers", item["settings"])
                with self.assertRaises(ValueError):
                    net.parse(value.split("#")[0] + "?plugin=unsupported")
        for method in ("none", "2022-blake3-aes-128-gcm"):
            with self.assertRaises(ValueError):
                net.parse(f"ss://{method}:bad@example.invalid:443")

    def test_network_lifecycle(self):
        gate = net.Gate()
        with patch.object(subprocess, "run") as run:
            run.return_value = Mock(returncode=0, stdout=b"isolated\n")
            self.assertEqual(gate.check(True), "missing")
            with self.assertRaises(RuntimeError):
                gate.require()
            net.SECRET.write_text("bad")
            self.assertEqual(gate.check(True), "invalid")
            net.configure("https://example.invalid:8080")
            run.return_value.stdout = b"passed\n"
            self.assertEqual(gate.check(True), "passed")
            run.side_effect = subprocess.TimeoutExpired("check", 10)
            self.assertEqual(gate.check(True), "blocked")
            with self.assertRaises(RuntimeError):
                gate.require()
            run.side_effect = None
            self.assertEqual(gate.check(True), "passed")
            run.return_value.stdout = b"unexpected"
            self.assertEqual(gate.check(True), "unsafe")

    def test_extra_interface_prevents_probe(self):
        with patch.object(socket, "if_nameindex", return_value=[(1, "lo"), (2, "eth0")]), \
                patch.object(socket, "create_connection") as connect:
            self.assertEqual(wire.check(), "unsafe")
            connect.assert_not_called()

    def test_dead_client_bypasses_cached_success_and_gates_replacement(self):
        gate = net.Gate()
        gate.current = lambda: "ss://fixture"
        gate.config = gate.current()
        gate.checked, gate.state = 100, "passed"
        gate.client = Mock()
        gate.client.proc.poll.return_value = 1
        def start(value):
            self.assertEqual(gate.state, "checking")
            gate.client.proc.poll.return_value = None
        gate.client.prepare.side_effect = start
        with patch.object(net.time, "monotonic", return_value=100.2), \
             patch.object(net.subprocess, "run", return_value=Mock(returncode=0, stdout=b"passed")):
            self.assertTrue(gate.due())
            self.assertEqual(gate.check(), "passed")
            self.assertFalse(gate.due())
            gate.client.prepare.assert_called_once()
            gate.client.prepare.side_effect = OSError("startup failed")
            gate.client.proc.poll.return_value = 1
            self.assertEqual(gate.check(), "blocked")
            with self.assertRaises(RuntimeError):
                gate.require()
            self.assertFalse(gate.due())

    def test_network_failure_retry_backoff_and_healthy_rate(self):
        net.configure("https://example.invalid:443")
        gate = net.Gate()
        with patch.object(net.time, "monotonic", return_value=100) as now, \
             patch.object(net.subprocess, "run", return_value=Mock(returncode=0, stdout=b"blocked")) as run:
            for delay in (3, 6, 12, 12):
                self.assertTrue(gate.due())
                self.assertEqual(gate.check(), "blocked")
                now.return_value += delay - 1
                self.assertFalse(gate.due())
                now.return_value += 1
            run.return_value.stdout = b"passed"
            self.assertEqual(gate.check(), "passed")
            self.assertEqual(gate.retry_interval, 3)
            now.return_value += 59
            self.assertFalse(gate.due())
            now.return_value += 1
            self.assertTrue(gate.due())
            gate.check()
            gate.recheck.set()
            self.assertFalse(gate.due())
            now.return_value += 3
            self.assertTrue(gate.due())
            gate.check()
            self.assertFalse(gate.recheck.is_set())

    def test_ssh_secret_only_on_stdin(self):
        value = "https://dev:placeholder@example.invalid:8080"
        with patch.object(subprocess, "run", return_value=Mock(returncode=0, stdout=b"missing")) as run:
            with self.assertRaises(ValueError):
                hosts.network_action(self.row["id"], 0, "set", value)
            run.assert_not_called()
            message = hosts.network_action(self.row["id"], 1, "set", value)
            self.assertEqual(run.call_args.kwargs["input"], value.encode())
            self.assertNotIn(value, str(run.call_args.args))
            self.assertNotIn(value, message)
            self.assertNotIn(value, (self.root / "prism-servers.json").read_text())

    def test_tui_hides_credentials(self):
        value = "https://dev:placeholder@example.invalid:8080"
        win = Mock()
        win.getmaxyx.return_value = (28, 100)
        win.get_wch.side_effect = iter("s" + value + "\n")
        with patch.object(picker.curses, "curs_set"), patch.object(hosts, "network_action") as configure:
            picker.network_dialog(win, self.row, 1)
            configure.assert_called_once_with(self.row["id"], 1, "set", value)
        self.assertNotIn("placeholder", str(win.addstr.call_args_list))


if __name__ == "__main__":
    unittest.main()
