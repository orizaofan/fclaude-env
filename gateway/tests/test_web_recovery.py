"""Offline regressions for the Web launcher and browser console."""
import importlib.util
from pathlib import Path
import socket
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("studio_web", ROOT / "scripts/studio_web.py")
web = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(web)


class WebTunnelTests(unittest.TestCase):
    def test_private_forward_and_noninteractive_retry(self):
        with mock.patch.object(web.subprocess, "run") as run:
            run.return_value.returncode = 0
            self.assertTrue(web.start("fixture", retry=True))
            args = run.call_args.args[0]
            self.assertIn("BatchMode=yes", args)
            self.assertIn("ControlPersist=no", args)
            self.assertIn("ExitOnForwardFailure=yes", args)
            self.assertIn("127.0.0.1:18083:127.0.0.1:18083", args)
            self.assertNotIn("ticket", " ".join(args))
            run.side_effect = subprocess.TimeoutExpired("ssh", 25)
            self.assertFalse(web.start("fixture", retry=True))

    def test_loss_active_browser_and_idle_exit(self):
        with mock.patch.object(web.time, "sleep"), mock.patch.object(
            web.time, "monotonic", side_effect=[0, 5, 1300, 1350, 2600]
        ), mock.patch.object(web, "running", side_effect=[False, True, True, True]), mock.patch.object(
            web, "browser_connected", side_effect=[True, False, False]
        ), mock.patch.object(web, "start") as start, mock.patch.object(web.subprocess, "run") as run:
            web.supervise("fixture")
            start.assert_called_once_with("fixture", retry=True)
            run.assert_called_once_with(web.control("fixture") + ["-O", "exit", "fixture"], timeout=5)

    def test_only_remove_stale_owned_sockets(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as d:
            path = Path(d) / "control"
            path.write_text("keep")
            self.assertFalse(web.free_control_path(path))
            self.assertEqual(path.read_text(), "keep")
            path.unlink()
            with socket.socket(socket.AF_UNIX) as server:
                server.bind(str(path))
                server.listen()
                self.assertFalse(web.free_control_path(path))
                self.assertTrue(path.is_socket())
            self.assertTrue(web.free_control_path(path))
            self.assertFalse(path.exists())

    def test_retry_budget(self):
        with mock.patch.object(web.time, "sleep"), mock.patch.object(
            web, "running", return_value=False
        ), mock.patch.object(web, "start", return_value=False) as start:
            web.supervise("fixture")
            self.assertEqual(start.call_count, 10)


if __name__ == "__main__":
    unittest.main()
