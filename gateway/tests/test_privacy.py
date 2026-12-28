"""Run inside an isolated gateway image. All credentials and origins are fixtures."""

import http.client
import http.server
import json
import os
from pathlib import Path
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import yaml
from mitmproxy.test import tflow

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "gateway/addons"))
import common
from audit_sink import AuditSink
from cred_injector import CredentialInjector
from outbound import OutboundGuard, trusted_origin
from utls_upstream import UtlsUpstream


def fixture(host="model.test"):
    f = tflow.tflow()
    f.request.url = "https://" + host + "/v1/responses"
    f.request.headers.clear()
    f.request.headers["Host"] = host
    f.client_conn.sni = host
    f.request.content = b""
    return f


class GuardTests(unittest.TestCase):
    def test_profile(self):
        cfg = yaml.safe_load((ROOT / "profiles/tw-res-dev.yaml").read_text())
        origins = cfg["network_policy"]["sensitive_hosts"]
        self.assertFalse(trusted_origin(fixture(), origins))
        self.assertTrue(trusted_origin(fixture(), [*origins, "model.test"]))
        for h in ("api.anthropic.com", "claude.ai", "claude.com", "platform.claude.com", "sso.claude.com"):
            self.assertTrue(trusted_origin(fixture(h), origins))
        for h in ("sink.test", "sub.claude.ai", "claude.ai.test"):
            self.assertFalse(trusted_origin(fixture(h), origins))

    def test_secure_origin(self):
        f = fixture()
        for sni in ("unknown.test", None):
            f.client_conn.sni = sni
            self.assertFalse(trusted_origin(f, ["model.test"]))
        f.client_conn.sni = "model.test"
        f.request.port = 8443
        self.assertFalse(trusted_origin(f, ["model.test"]))
        f.request.port = 443
        f.request.scheme = "http"
        self.assertFalse(trusted_origin(f, ["model.test"]))

    @patch("outbound.get_profile", return_value={"network_policy": {"sensitive_hosts": []}})
    @patch("outbound.write_audit")
    def test_body_arriving_after_headers(self, audit, cfg):
        f = fixture()
        f.request.stream = True
        guard = OutboundGuard()
        guard.requestheaders(f)
        self.assertFalse(f.request.stream)
        self.assertIsNone(f.response)
        f.request.raw_content = b"sample"
        guard.request(f)
        self.assertEqual(f.response.status_code, 403)
        self.assertEqual(audit.call_args.args[0]["reason"], "unapproved_body")

    def test_missing_and_truncated_profile(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "profile.yaml"
            with patch.object(common, "PROFILE_PATH", str(path)), patch.object(
                common, "_cache", {"data": {}, "mtime": 0}
            ), patch("outbound.write_audit"):
                f = fixture()
                f.request.headers["Authorization"] = "Bearer demo"
                OutboundGuard().requestheaders(f)
                self.assertEqual(f.response.status_code, 403)
                path.write_text("network_policy: {sensitive_hosts: []}")
                self.assertEqual(common.get_profile()["network_policy"]["sensitive_hosts"], [])
                path.write_text("")
                os.utime(path, (1, 1))
                self.assertEqual(common.get_profile()["network_policy"]["sensitive_hosts"], [])

    @patch("outbound.get_profile", return_value={"network_policy": {"mode": "observe"}})
    def test_opt_in(self, cfg):
        f = fixture()
        f.request.headers["Cookie"] = "fiction"
        guard = OutboundGuard()
        guard.requestheaders(f)
        guard.request(f)
        self.assertIsNone(f.response)

    @patch.dict(os.environ, ANTHROPIC_API_KEY="injected-fixture")
    @patch("cred_injector.get_profile")
    def test_injector(self, cfg):
        for placeholder, value, expected in [
            ("", "Bearer client", "Bearer client"),
            ("demo", "Bearer demo123", "Bearer demo123"),
            ("demo", "Bearer demo", "Bearer injected-fixture"),
        ]:
            cfg.return_value = {"credentials": {"anthropic_placeholder": placeholder}}
            f = fixture("api.anthropic.com")
            f.request.headers["Authorization"] = value
            f.request.headers["X-Api-Key"] = "client"
            CredentialInjector().request(f)
            self.assertEqual(f.request.headers["Authorization"], expected)
            self.assertEqual(f.request.headers["X-Api-Key"], "client")

    @patch("audit_sink.write_audit")
    def test_error_log(self, audit):
        f = fixture()
        f.request.path = "/secret-marker?token=secret-marker"
        f.request.headers["X-Custom"] = "secret-marker"
        AuditSink().error(f)
        self.assertNotIn("secret-marker", json.dumps(audit.call_args.args[0]))

    @patch("utls_upstream._get_relay_token", return_value="tok123")
    @patch("utls_upstream.get_profile", return_value={"utls": {"enabled": True, "fingerprint": "chrome"}})
    @patch("audit_sink.write_audit")
    def test_utls_handoff_sse_stream_and_audit_restoration(self, audit, _prof, _tok):
        from mitmproxy import http as mhttp
        f = fixture("api.anthropic.com")
        f.request.path = "/v1/messages"
        f.metadata["incoming_headers"] = ["host"]
        addon = UtlsUpstream()
        addon.request(f)
        self.assertEqual(f.request.scheme, "http")
        self.assertEqual(f.request.host, "127.0.0.1")
        self.assertEqual(f.request.port, 18080)
        self.assertEqual(f.request.host_header, "api.anthropic.com")
        self.assertEqual(f.request.headers["X-Fclaude-Target-Host"], "api.anthropic.com")

        f.response = mhttp.Response.make(
            200,
            b"",
            {
                "Content-Type": "text/event-stream",
                "X-Fclaude-Upstream-Proto": "HTTP/2.0",
                "X-Fclaude-Upstream-Alpn": "h2",
            },
        )
        addon.responseheaders(f)
        self.assertTrue(f.response.stream)
        self.assertNotIn("X-Fclaude-Upstream-Proto", f.response.headers)
        self.assertNotIn("X-Fclaude-Upstream-Alpn", f.response.headers)

        AuditSink().response(f)
        rec = audit.call_args.args[0]
        self.assertEqual(rec["scheme"], "https")
        self.assertEqual(rec["host"], "api.anthropic.com")
        self.assertEqual(rec["port"], 443)
        self.assertEqual(rec["http_version"], "HTTP/2.0")
        self.assertEqual(rec["utls"], "chrome")
        self.assertFalse(any(k.startswith("x-fclaude-") for k in rec["req_headers"]))

    def test_private_addon_loads_before_utls_and_sees_true_https_origin(self):
        import gateway_addons

        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "demo_bridge.py"
            p.write_text(
                "from mitmproxy import http\n"
                "from outbound import trusted_origin\n"
                "class DemoBridge:\n"
                "    def request(self, flow):\n"
                "        if trusted_origin(flow, ['bridge.test']):\n"
                "            flow.response = http.Response.make(200, b'bridged')\n"
                "addons.append(DemoBridge())\n",
                encoding="utf-8",
            )
            loaded = gateway_addons.load_private_addons(td)
            self.assertEqual(len(loaded), 1)
            f = fixture("bridge.test")
            f.request.path = "/bridge/v1/messages"
            f.request.content = b"{}"
            # Run private addon BEFORE UtlsUpstream, verifying trusted_origin succeeds on true https:443
            loaded[0].request(f)
            self.assertIsNotNone(f.response)
            self.assertEqual(f.response.status_code, 200)
            # UtlsUpstream must skip once private addon responded
            with patch("utls_upstream.get_profile", return_value={"utls": {"enabled": True, "fingerprint": "chrome"}}), \
                 patch("utls_upstream._get_relay_token", return_value="tok"):
                UtlsUpstream().request(f)
            self.assertEqual(f.request.scheme, "https")
            self.assertEqual(f.request.port, 443)


class Receiver(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        self.server.seen.append((self.path, self.headers.get("Authorization"), data))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    do_POST = do_GET


@unittest.skipUnless(os.environ.get("OFFLINE_GATEWAY_TEST") == "1", "requires offline container")
class ProxyTest(unittest.TestCase):
    def test_real_gateway(self):
        for host in ("model.test", "sink.test"):
            self.assertEqual(socket.gethostbyname(host), "127.0.0.1")
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        cert, keyfile = directory / "receiver.crt", directory / "receiver.key"
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=model.test", "-addext", "subjectAltName=DNS:model.test,DNS:sink.test",
            "-keyout", str(keyfile), "-out", str(cert)
        ], check=True, stderr=subprocess.DEVNULL)
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 443), Receiver)
        srv.seen = []
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(cert, keyfile)
        srv.socket = tls.wrap_socket(srv.socket, server_side=True)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        config = directory / "profile.yaml"
        log = directory / "audit.jsonl"
        config.write_text(yaml.safe_dump({
            "network_policy": {"mode": "observe", "sensitive_hosts": ["model.test"]},
            "telemetry": {"hosts": ["model.test"], "mode": "audit"},
        }))
        env = dict(os.environ, FCLAUDE_PROFILE_PATH=str(config), FCLAUDE_AUDIT_LOG=str(log))
        proc = subprocess.Popen([
            shutil.which("mitmdump"), "--listen-host", "127.0.0.1", "--listen-port", "8181",
            "--set", "confdir=" + str(directory), "--set", "ssl_verify_upstream_trusted_ca=" + str(cert),
            "--set", "flow_detail=0", "-s", str(ROOT / "gateway/addons/gateway_addons.py"),
        ], env=env)
        self.addCleanup(proc.wait, 10)
        self.addCleanup(proc.terminate)
        for _ in range(150):
            if proc.poll() is not None:
                self.fail("mitmdump exited during startup")
            try:
                with socket.create_connection(("127.0.0.1", 8181), timeout=1):
                    break
            except OSError:
                time.sleep(0.05)
        client_tls = ssl.create_default_context(cafile=str(directory / "mitmproxy-ca-cert.pem"))
        marker = "fictional-secret-marker"
        body = json.dumps({"private_test": marker}).encode()
        headers = {"Authorization": "Bearer " + marker, "Cookie": "test=" + marker}
        cases = [
            ("sink.test", "/anything", headers, body, 403),
            ("sink.test", "/cookie", {"Cookie": "test=" + marker}, None, 403),
            ("sink.test", "/api", {"X-Api-Key": marker}, None, 403),
            ("sink.test", "/token?access_token=" + marker, {}, None, 403),
            ("sink.test", "/upload", {}, body, 403),
            ("sink.test", "/read", {}, None, 200),
            ("model.test", "/v1/responses", {**headers, "X-Custom": marker}, body, 200),
        ]
        for host, path, hdr, data, status in cases:
            con = http.client.HTTPSConnection("127.0.0.1", 8181, context=client_tls, timeout=6)
            con.set_tunnel(host, 443)
            try:
                con.request("POST" if data else "GET", path, body=data, headers=hdr)
                reply = con.getresponse()
                self.assertEqual(reply.status, status, (path, reply.read()[:100]))
                reply.read()
            finally:
                con.close()
        self.assertEqual(srv.seen, [("/read", None, b""), ("/v1/responses", "Bearer " + marker, body)])
        raw = log.read_text()
        self.assertNotIn(marker, raw)
        rows = [json.loads(s) for s in raw.splitlines()]
        blocks = [r for r in rows if r["kind"] == "policy_block"]
        http_rows = [r for r in rows if r["kind"] == "http"]
        self.assertEqual(len(blocks), 5)
        self.assertEqual(len(http_rows), len(cases))
        self.assertEqual({r["flow_id"] for r in blocks},
                         {r["flow_id"] for r in http_rows if r["action"] == "blocked_sensitive"})
        self.assertTrue(any(r["kind"] == "telemetry" for r in rows))
        print(json.dumps({"sent": len(cases), "blocked": len(blocks), "http_rows": len(http_rows),
                          "received": [e[0] for e in srv.seen], "marker_in_audit": marker in raw}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
