"""Offline regression tests for the common management views. No Docker or SSH."""

import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import prism_control as control
import prism_fleet as fleet
import prism_hosts as hosts
import prism_ops as ops
import prism_picker as picker


class Controls(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.row = {"id": "1" * 16, "alias": "example", "label": "Test"}
        for name, val in [
            ("ARCHIVES", "snapshots"),
            ("KEYS", "keys"),
            ("WATCH", "watch"),
        ]:
            obj = patch.object(control, name, self.root / val)
            obj.start()
            self.addCleanup(obj.stop)
        state = patch.object(
            hosts, "snapshot", return_value={"servers": [self.row], "revision": 2}
        )
        state.start()
        self.addCleanup(state.stop)

    def test_no_foreign_chain_or_stale_request(self):
        with patch.object(control, "request") as send:
            for action, rev in [
                ("chain", 2),
                ("enable", 1),
                ("oops", 2),
                ("validate", 2),
            ]:
                with self.assertRaises(ValueError):
                    control.manage(self.row["id"], rev, action)
            send.assert_not_called()

    def test_options_go_only_to_stdin(self):
        with patch.object(subprocess, "run", return_value=Mock(stdout=b"{}")) as send:
            control.request(self.row, "chain", {"exit": "example-value"})
            self.assertNotIn("example-value", str(send.call_args.args))
            self.assertIn(b"example-value", send.call_args.kwargs["input"])

    def test_endpoint_changes_are_blocked(self):
        self.row["alias"] = hosts.LOCAL
        with (
            patch.object(control, "kind", return_value="mac"),
            patch.object(hosts, "wake_local"),
            patch.object(control, "entry_host", return_value="example.invalid"),
            patch.object(control, "request") as send,
        ):
            with self.assertRaises(ValueError):
                control.manage(
                    self.row["id"],
                    2,
                    "chain",
                    {"entry": "vless://demo@other.invalid:443"},
                )
            send.assert_not_called()

    def test_no_single_hop_overwrite(self):
        self.row["alias"] = hosts.LOCAL
        (self.root / "transit.py").touch()
        with (
            patch.object(hosts, "MAC_HOME", self.root),
            patch.object(subprocess, "run") as send,
        ):
            for action in ("set", "clear"):
                with self.assertRaises(ValueError):
                    hosts.network_action(self.row["id"], 2, action, "example")
            send.assert_not_called()

    def test_monitor_transitions_and_no_repeat(self):
        up = {"state": "up", "region": "TW", "epoch": 1}
        with patch.object(control, "notice") as notify:
            for i, r in enumerate(
                [
                    up,
                    up,
                    {"state": "blocked"},
                    {"state": "blocked"},
                    up,
                    dict(up, epoch=2),
                    dict(up, epoch=3),
                    dict(up, epoch=4, region="HK"),
                ]
            ):
                control.observe(self.row, r, i + 10000)
            self.assertEqual(
                [c.args[1] for c in notify.call_args_list],
                ["代理预检失败", "恢复联网", "出口地址变化", "出口地区变化"],
            )
            self.assertEqual(control.watch_path(self.row).stat().st_mode & 511, 0o600)

    def test_paused_watch_does_not_connect(self):
        with patch.object(control, "request") as submit:
            control.sample(self.row)
            control.manage(self.row["id"], 2, "disable")
            control.sample(self.row)
            submit.assert_not_called()

    def test_archive_tamper_aborts_before_upload(self):
        stub = {
            "count": 2,
            "different": 0,
            "runtime": True,
            "image": True,
            "units": True,
            "limits": True,
        }
        with patch.object(
            control, "request", side_effect=[{"blob": "A" * 128}, stub]
        ) as send:
            control.snapshot(self.row, "backup")
            archive = control.archives(self.row)[0]
            self.assertEqual(archive.stat().st_mode & 511, 0o600)
            archive.write_bytes(archive.read_bytes()[:-1] + b"X")
            with self.assertRaises(ValueError):
                control.snapshot(self.row, "restore")
            self.assertEqual(send.call_count, 2)

    def test_tui_cancel_restore_and_run_trial(self):
        win, pool = Mock(), Mock()
        win.getmaxyx.return_value = (24, 90)
        win.get_wch.side_effect = ["o", "\x1b", "t", "q"]
        pool.submit.return_value.result.return_value = ["ok"]
        picker.operations_dialog(win, self.row, 2, pool)
        self.assertEqual(
            [x.args[3] for x in pool.submit.call_args_list], ["overview", "trial"]
        )

    def test_tui_hides_mac_credentials_and_needs_confirm(self):
        win, pool = Mock(), Mock()
        win.getmaxyx.return_value = (24, 90)
        win.get_wch.side_effect = ["c", "\n", "q"]
        pool.submit.return_value.result.return_value = ["ok"]
        with (
            patch.object(control, "kind", return_value="mac"),
            patch.object(picker, "ask", side_effect=["hidden1", "hidden2"]) as prompt,
        ):
            picker.operations_dialog(win, self.row, 2, pool)
            self.assertTrue(all(x.kwargs["secret"] for x in prompt.call_args_list))
            self.assertNotIn("hidden1", str(win.addstr.call_args_list))
            self.assertEqual(pool.submit.call_args.args[3], "chain")


class Server(unittest.TestCase):
    def test_validation(self):
        for v in (
            [True, 512, 100],
            [1, 0, 100],
            [-1, 512, 64],
            [0.3, 1024, 64],
            [1, 1024, 999999],
            [1, 512],
            [float("nan"), 1024, 100],
        ):
            with self.assertRaises(ops.Refused):
                ops.validate(v)
        self.assertIn("1536m", ops.quota_args([1, 1536, 256]))

    def test_trial_uses_isolated_new_container(self):
        text = "ubuntu 24.04\nv22.24.0\ntmux 3.4\n2.1.358\nPython 3.12.3\ngit version 2.43.0"
        with (
            patch.object(ops, "base_tag", return_value="image"),
            patch.object(ops, "docker", return_value=text) as run,
        ):
            ops.trial([1, 1536, 256], "gateway")
            argv = run.call_args.args
            self.assertEqual(argv[argv.index("--network") + 1], "none")
            self.assertNotIn("--mount", argv)
            self.assertNotIn(ops.BOX, argv)
            self.assertIn("--rm", argv)

    def test_busy_rejects_live_update(self):
        with (
            patch.object(ops, "trial"),
            patch.object(
                ops,
                "inspect",
                return_value={
                    "Memory": 2048 * ops.MIB,
                    "PidsLimit": 512,
                    "NanoCpus": 10**9,
                },
            ),
            patch.object(ops, "busy", return_value=True),
            patch.object(ops, "resources", return_value={"usage": [1, 64, 2]}),
            patch.object(ops, "docker") as run,
            patch.object(ops.os, "sysconf", return_value=10000000),
        ):
            with self.assertRaisesRegex(ops.Refused, "busy"):
                ops.set_limits([1, 1536, 256], "cloud", True)
            run.assert_not_called()

    def test_no_probes_outside_isolation(self):
        with (
            patch.dict(sys.modules, {"fclaude": Mock()}),
            patch.object(ops.health, "isolation", return_value=False),
            patch.object(ops, "docker") as run,
        ):
            self.assertEqual(ops.route("mac")["state"], "isolation")
            run.assert_not_called()

    def test_no_chain_fallback(self):
        with (
            patch.dict(sys.modules, {"fclaude": Mock()}),
            patch.object(ops.health, "isolation", return_value=True),
            patch.object(ops, "mac_chain"),
            patch.object(ops, "loopback", side_effect=[False, True]),
            patch.object(ops, "docker") as run,
        ):
            self.assertEqual(ops.route("mac")["state"], "chain")
            run.assert_not_called()

    def test_upgrade_of_previous_release_manifest(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(fleet, "verify"),
            patch.object(fleet, "SCRIPTS", Path(tmp)),
            patch.object(fleet, "STATE", Path(tmp) / "state"),
        ):
            old = {
                k: None
                for k in fleet.COMMON
                if k not in ("prism_ops.py", "prism_base.Dockerfile")
            }
            fleet.STATE.write_text(json.dumps({"current": old}))
            fleet.release(False, "update", fleet.bundle(False))
            self.assertTrue((Path(tmp) / "prism_ops.py").exists())
            fleet.release(False, "rollback", None)
            self.assertFalse((Path(tmp) / "prism_ops.py").exists())

    def test_encrypted_snapshot_roundtrip_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp).resolve() / "config"
            target.write_bytes(b"private-example")
            params = {"key": base64.b64encode(os.urandom(32)).decode(), "id": "one"}
            cfg = {
                "Memory": 2048 * ops.MIB,
                "PidsLimit": 512,
                "NanoCpus": 10**9,
                "Runtime": "prism-runsc",
            }
            with (
                patch.object(ops, "STORE", Path(tmp)),
                patch.object(ops, "snapshot_paths", return_value={"config": target}),
                patch.object(ops, "inspect", return_value=cfg),
                patch.object(ops, "docker", return_value="image"),
                patch.object(ops, "registration", return_value={"name": "prism-runsc"}),
                patch.object(ops, "base_tag", return_value="tag"),
                patch.object(ops, "busy", return_value=False),
                patch.object(fleet, "verify") as verify,
            ):
                params.update(ops.snapshot("cloud", params, "backup"))
                self.assertNotIn(b"private-example", base64.b64decode(params["blob"]))
                target.write_bytes(b"new")
                self.assertEqual(
                    ops.snapshot("cloud", params, "verify")["different"], 1
                )
                self.assertEqual(target.read_bytes(), b"new")
                verify.side_effect = RuntimeError()
                with self.assertRaises(RuntimeError):
                    ops.snapshot("cloud", params, "restore")
                self.assertEqual(target.read_bytes(), b"new")
                verify.side_effect = None
                ops.snapshot("cloud", params, "restore")
                self.assertEqual(target.read_bytes(), b"private-example")
                from cryptography.exceptions import InvalidTag

                with self.assertRaises(InvalidTag):
                    ops.snapshot("cloud", dict(params, id="other"), "restore")
