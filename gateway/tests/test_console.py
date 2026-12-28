"""Offline HTTP and PTY tests. No Docker daemon or running user session needed."""
import base64
import http.client
import json
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import types
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from airlock_server import AirlockServer, make_handler
import studio_console


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        self.dispatch = mock.Mock(container="fixture", tmux_session="fixture")
        self.dispatch.container_state.return_value = {"running": True, "paused": False}
        self.runtime = types.SimpleNamespace(token=secrets.token_urlsafe(), dispatcher=self.dispatch,
                                             _stop=threading.Event())
        self.server = AirlockServer(("127.0.0.1", 0), None)
        self.port = self.server.server_port
        self.server.RequestHandlerClass = make_handler(self.runtime, self.port)
        threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True).start()
        self.origin = f"http://127.0.0.1:{self.port}"
        self.auth = {"Authorization": "Bearer " + self.runtime.token}
        self.headers = {**self.auth, "Origin": self.origin, "Content-Type": "application/json",
                        "X-Studio-Console": "1"}

    def tearDown(self):
        self.runtime._stop.set()
        self.server.shutdown()
        self.server.server_close()

    def request(self, body=None, path="/api/console", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=4)
        self.addCleanup(conn.close)
        conn.request("GET" if body is None else "POST", path,
                     None if body is None else json.dumps(body),
                     headers={**(self.headers if headers is None else headers), "Connection": "close"})
        response = conn.getresponse()
        self.addCleanup(response.close)
        return response

    def test_single_use_login_and_same_origin_assets(self):
        self.assertEqual(self.request({}, "/api/console-link").status, 403)
        response = self.request({}, "/api/console-link", self.auth)
        ticket = json.load(response)["ticket"]
        path = "/console?ticket=" + ticket
        login = self.request(path=path, headers={})
        self.assertEqual(login.status, 302)
        self.assertEqual(login.getheader("Location"), "/console")
        cookie = login.getheader("Set-Cookie")
        self.assertIn("HttpOnly", cookie)
        self.assertEqual(self.request(path=path, headers={}).status, 401)
        for asset in studio_console.ASSETS:
            self.assertEqual(self.request(path=asset, headers={}).status, 401)
            r = self.request(path=asset, headers={"Cookie": cookie.split(";")[0]})
            self.assertEqual(r.status, 200)
            self.assertIn("frame-ancestors 'none'", r.getheader("Content-Security-Policy"))
            self.assertTrue(r.read())

    def test_reject_invalid_origin_and_size_without_spawning(self):
        body = dict(op="open", cols=90, rows=25)
        with mock.patch("studio_console.subprocess.Popen") as launch:
            self.assertEqual(self.request(body, headers={}).status, 401)
            self.assertEqual(self.request(body, headers=self.auth).status, 403)
            for k, v in (("Origin", "https://example.invalid"), ("X-Studio-Console", ""),
                         ("Content-Type", "text/plain")):
                self.assertEqual(self.request(body, headers={**self.headers, k:v}).status, 403)
            self.assertEqual(self.request(dict(body, rows=-1)).status, 400)
            self.assertEqual(self.request(dict(op="input", id="missing", text="test")).status, 400)
            self.dispatch.container_state.return_value["paused"] = True
            self.assertEqual(self.request(body).status, 400)
            launch.assert_not_called()

    def test_interactive_input_resize_and_detach(self):
        child = """
import os
print("studio 123 /dev/pts/7",flush=True)
print("READY",flush=True)
while True:
    text=input()
    size=os.get_terminal_size()
    print("reply="+text+"@%dx%d"%(size.columns,size.lines),flush=True)
"""
        popen = subprocess.Popen
        def fixture(cmd, **kwargs):
            self.assertEqual(cmd[:5], ["docker", "exec", "-it", "fixture", "/usr/local/bin/enter-dev"])
            self.assertNotIn("ignored", " ".join(cmd))
            self.assertEqual(cmd[-1], "=fixture")
            return popen([sys.executable, "-u", "-c", child], **kwargs)

        clients = "122 /dev/pts/6\n123 /dev/pts/7\n124 /dev/pts/8\n"
        with mock.patch("studio_console.subprocess.Popen", side_effect=fixture), mock.patch(
            "studio_console.subprocess.run", return_value=subprocess.CompletedProcess([], 0, clients)
        ) as run:
            stream = self.request(dict(op="open", cols=80, rows=24, command="ignored", session="ignored"))
            self.assertEqual(stream.status, 200)
            key = json.loads(stream.readline())["id"]
            def wait_for(text):
                output = b""
                for _ in range(6):
                    frame = stream.readline()
                    if not frame:
                        break
                    output += base64.b64decode(json.loads(frame).get("output", ""))
                    if text.encode() in output:
                        return
                self.fail("Missing PTY output")
            wait_for("READY")
            self.assertEqual(self.request(dict(id=key, op="resize", cols=102, rows=30)).status, 200)
            self.assertEqual(self.request(dict(id=key, op="input", text="hello\r")).status, 200)
            wait_for("reply=hello@102x30")
            self.assertEqual(self.request(dict(id=key, op="detach")).status, 200)
            stream.read()
            self.assertEqual(run.call_args.args[0][-3:], ["detach-client", "-t", "/dev/pts/7"])
            self.assertEqual(self.request(dict(id=key, op="input", text="late")).status, 400)

    def test_reused_tty_must_not_be_detached(self):
        view = studio_console.Viewer.__new__(studio_console.Viewer)
        view.container, view.session = "fixture", "=fixture"
        view.client = "123", "/dev/pts/7"
        view.proc = mock.Mock()
        view.proc.poll.return_value = 0
        with mock.patch("studio_console.subprocess.run", return_value=subprocess.CompletedProcess(
            [], 0, "123 /dev/pts/8\n124 /dev/pts/7\n"
        )) as run:
            view._detach_client()
            run.assert_called_once()
            self.assertIn("list-clients", run.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
