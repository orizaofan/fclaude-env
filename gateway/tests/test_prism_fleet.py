import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import prism_fleet as fleet
import prism_health as health
import prism_hosts as hosts
import prism_picker as picker
import prism_runsc as runsc
import prism_web_link as web


class Releases(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(tmp.name)
        fleet.SCRIPTS.mkdir()
        Path(".runtime").mkdir()
        fleet.STORE.mkdir(mode=0o700)
        self.bundle = fleet.bundle(False)
        self.verify = patch.object(fleet, "verify")
        self.verify.start()
        self.addCleanup(self.verify.stop)

    def test_update_reapply_and_rollback(self):
        self.assertEqual(fleet.release(False, "update", self.bundle), "update")
        old = fleet.STATE.read_bytes()
        self.assertEqual(fleet.release(False, "update", self.bundle), "same")
        self.assertEqual(old, fleet.STATE.read_bytes())
        changed = {**self.bundle, "console.css": fleet.encode(b"body {}")}
        fleet.release(False, "update", changed)
        self.assertEqual((fleet.SCRIPTS / "console.css").read_bytes(), b"body {}")
        fleet.release(False, "rollback", None)
        self.assertEqual(fleet.STATE.stat().st_mode & 0o777, 0o600)
        self.assertEqual(
            fleet.encode((fleet.SCRIPTS / "console.css").read_bytes()),
            self.bundle["console.css"],
        )
        with self.assertRaises(KeyError):
            fleet.release(False, "rollback", None)

    def test_restore_on_failed_smoke_test(self):
        with (
            patch.object(fleet, "verify", side_effect=RuntimeError),
            self.assertRaises(RuntimeError),
        ):
            fleet.release(False, "update", self.bundle)
        self.assertFalse(fleet.STATE.exists())
        self.assertEqual(list(fleet.SCRIPTS.iterdir()), [])

    def test_reject_extra_file_symlink_and_local_edits(self):
        with self.assertRaises(ValueError):
            fleet.release(False, "update", {**self.bundle, "../fclaude.py": "bad"})
        target = fleet.SCRIPTS / "console.css"
        target.symlink_to("../missing")
        with self.assertRaises(ValueError):
            fleet.release(False, "update", self.bundle)
        target.unlink()
        target.write_text("local")
        with self.assertRaises(ValueError):
            fleet.release(False, "update", self.bundle)
        self.assertEqual(target.read_text(), "local")

    def test_backup_integrity_and_post_release_drift(self):
        fleet.release(False, "update", self.bundle)
        state = json.loads(fleet.STATE.read_bytes())
        state["backup"]["console.css"] = fleet.encode(b"unexpected")
        fleet.STATE.write_text(json.dumps(state))
        with self.assertRaises(ValueError):
            fleet.release(False, "rollback", None)
        (fleet.SCRIPTS / "console.css").write_text("local")
        with self.assertRaises(ValueError):
            fleet.release(False, "update", self.bundle)

    def test_access_review_never_reads_values(self):
        Path(".runtime/airlock").mkdir()
        for file in (Path(".runtime/airlock/token"), Path(".secrets.env")):
            file.write_text("private-value")
            file.chmod(0o644)
        with patch.object(Path, "read_bytes", side_effect=AssertionError):
            self.assertEqual(fleet.credentials(False), "unsafe")
            self.assertEqual(fleet.credentials(False, True), "private")
        self.assertEqual(file.read_text(), "private-value")
        file.unlink()
        file.symlink_to(".runtime/airlock/token")
        self.assertEqual(fleet.credentials(False, True), "unsafe")

    def test_audit_allowlist_and_retention(self):
        with self.assertRaises(ValueError):
            fleet.audit("private-value", True)
        fleet.LOG.write_text(json.dumps([[1, "inspect", True]] * 100))
        fleet.audit("update", False)
        self.assertEqual(len(json.loads(fleet.LOG.read_bytes())), 100)
        self.assertEqual(fleet.LOG.stat().st_mode & 0o777, 0o600)

    def test_pins_and_packages(self):
        self.assertEqual(fleet.PIN, runsc.VERSION)
        self.assertEqual(fleet.BINARY, runsc.BINARY)
        self.assertEqual(set(fleet.BINARY), {"aarch64", "x86_64"})
        self.assertNotIn("prism_model.py", self.bundle)
        self.assertIn("prism_model.py", fleet.bundle(True))
        for name in (
            "fclaude.py",
            "prism_wire.py",
            ".secrets.env",
            "prism_cloud/model.py",
        ):
            self.assertNotIn(name, fleet.bundle(True))

    def test_upgrade_only_managed_runtime(self):
        cfg = {
            "default-runtime": "runc",
            "runtimes": {runsc.NAME: {**runsc.SPEC, "path": "/external"}},
        }
        with self.assertRaises(ValueError):
            runsc.merge(json.dumps(cfg), upgrade=True)
        cfg["runtimes"][runsc.NAME]["path"] = (
            "/usr/local/lib/prism-gvisor-20260101.0/runsc"
        )
        new = json.loads(runsc.merge(json.dumps(cfg), upgrade=True))
        self.assertEqual(new["default-runtime"], "runc")
        self.assertEqual(new["runtimes"][runsc.NAME], runsc.SPEC)


class Management(unittest.TestCase):
    def test_gateway_denied_when_not_isolated(self):
        api = Mock(
            return_value={
                "sandbox_runtime": "runsc-stealth",
                "sandbox_running": True,
                "sandbox_paused": False,
            }
        )
        with (
            patch.object(health, "gateway_isolation", return_value=False),
            patch.object(health, "gateway_proxy") as proxy,
            patch.object(health, "gateway_client") as model,
        ):
            self.assertFalse(health.gateway_ready())
            report = health.diagnose(api, gateway=True)
            self.assertEqual(report["isolation"], "failed")
            proxy.assert_not_called()
            model.assert_not_called()

    def test_gateway_only_accepts_internal_pair(self):
        for internal, names, expect in [
            (True, ["fclaude-sandbox", "fclaude-gateway"], True),
            (False, ["fclaude-sandbox", "fclaude-gateway"], False),
            (True, ["fclaude-sandbox", "other"], False),
        ]:
            data = {
                "Internal": internal,
                "Containers": {i: {"Name": v} for i, v in enumerate(names)},
            }
            with patch.object(
                subprocess,
                "check_output",
                side_effect=[b'{"a":{"NetworkID":"n"}}', json.dumps([data]).encode()],
            ):
                self.assertIs(health.gateway_isolation(), expect)

    def test_gateway_cli_is_stateless_and_requires_model(self):
        data = {"type": "result", "result": "ok", "modelUsage": {"gpt-6.3-astra": {}}}
        with patch.object(
            subprocess, "check_output", return_value=json.dumps(data).encode()
        ) as run:
            self.assertEqual(health.gateway_client("hello"), "ok")
            args = run.call_args.args[0]
            self.assertIn("--no-session-persistence", args)
            self.assertEqual(args[args.index("--tools") + 1], "")
            run.return_value = b'{"type":"result","result":"ok"}'
            with self.assertRaises(RuntimeError):
                health.gateway_client("hello")

    def test_never_run_unknown_actions_or_primary_drills(self):
        state = {"revision": 3, "servers": [{"id": "legacy", "alias": "primary"}]}
        with (
            patch.object(hosts, "snapshot", return_value=state),
            patch.object(subprocess, "run") as execute,
        ):
            for rev, action in [(2, "update"), (3, "runtime"), (3, "other")]:
                with self.assertRaises(ValueError):
                    hosts.fleet_action("legacy", rev, action)
            with self.assertRaises(ValueError):
                hosts.health_action("legacy", 3, "prism-runsc")
            execute.assert_not_called()
            execute.return_value.stdout = b'{"version":"private-value"}'
            with self.assertRaisesRegex(ValueError, "未确认"):
                hosts.fleet_action("legacy", 3, "inspect")

    def test_gateway_web_blocks_on_failed_preflight(self):
        with patch.object(
            subprocess, "run", return_value=Mock(returncode=42, stdout=b"")
        ), self.assertRaisesRegex(ValueError, "预检失败"):
            web.ticket("primary", "ctl")
        self.assertLess(
            web.LOGIN.index("gateway_ready()"), web.LOGIN.index("/api/console-link")
        )

    def test_tui_requires_confirmation(self):
        win, pool = Mock(), Mock()
        win.getmaxyx.return_value = (24, 96)
        win.get_wch.side_effect = ["u", "\x1b", "g", "b", "\n", "q"]
        pool.submit.return_value.result.return_value = []
        picker.fleet_dialog(win, {"label": "test", "id": "legacy"}, 2, pool)
        self.assertEqual(
            [c.args[-1] for c in pool.submit.call_args_list], ["inspect", "rollback"]
        )
