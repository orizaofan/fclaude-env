"""Mac VM integration tests with no live VM, server inventory or credentials."""

import hashlib
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import prism_hosts as hosts
import prism_mac as mac
import prism_web_link as web


class MacTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        for obj, key, value in [
            (hosts, "STORE", self.home / "store"),
            (hosts, "MAC_HOME", self.home),
            (mac, "HOME", self.home),
            (mac, "VM", self.home / "vm"),
        ]:
            change = patch.object(obj, key, value)
            change.start()
            self.addCleanup(change.stop)

    def test_register_keeps_default_and_does_not_probe_vps(self):
        old = hosts.change("add", 0, alias="old")["servers"][0]
        hosts.change("default", 1, old["id"])
        with patch.object(hosts, "probe") as probe:
            first = mac.register()
            state, row = mac.register()
            probe.assert_not_called()
        self.assertEqual(first, (state, row))
        self.assertEqual(hosts.quick(state), old)
        self.assertNotEqual(old["port"], row["port"])
        self.assertEqual(hosts.ssh_args("old"), [hosts.SSH])

    def test_local_target_only_uses_private_config(self):
        cfg = self.home / "ssh.conf"
        self.assertEqual(hosts.ssh_args(hosts.LOCAL.upper()), [hosts.SSH, "-F", str(cfg)])
        with self.assertRaises(ValueError):
            mac.configure_ssh("22\nProxyCommand false")
        mac.configure_ssh(23199)
        self.assertEqual(cfg.stat().st_mode & 0o077, 0)
        if Path(hosts.SSH).exists():
            args = subprocess.check_output(
                [*hosts.ssh_args(hosts.LOCAL), "-G", "-T", hosts.LOCAL], text=True
            ).splitlines()
            for arg in [
                "hostname 127.0.0.1",
                "port 23199",
                "hostkeyalias lima-prism",
                "identityagent none",
            ]:
                self.assertIn(arg, args)

    def test_integrity_before_unpack(self):
        def fake(cmd, **kwargs):
            Path(cmd[cmd.index("-o") + 1]).write_bytes(b"image")

        path = self.home / "download"
        with patch.object(subprocess, "run", side_effect=fake):
            with self.assertRaises(ValueError):
                mac.download("https://example.invalid", path, "0" * 64)
            self.assertFalse(path.exists())
            mac.download("https://example.invalid", path, hashlib.sha512(b"image").hexdigest())
        self.assertEqual(path.read_bytes(), b"image")

    def test_cold_start_does_not_reinstall_and_stop_preserves_vm(self):
        stopped = {"status": "Stopped"}
        running = {"status": "Running", "sshAddress": "127.0.0.1", "sshLocalPort": 49001}
        info = {"standard": True, "network": "missing", "ready": False}
        with (
            patch.object(mac, "instance", side_effect=[stopped, running, running, stopped]),
            patch.object(mac, "lima") as lima,
            patch.object(mac.deploy, "install") as install,
            patch.object(hosts, "probe", return_value=info) as probe,
        ):
            self.assertEqual(mac.wake(), info)
            probe.assert_called_once_with(hosts.LOCAL)
            self.assertTrue((self.home / "ssh.conf").exists())
            mac.locked(mac.stop)
            self.assertFalse((self.home / "ssh.conf").exists())
            self.assertEqual([c.args for c in lima.call_args_list], [("start", "prism"), ("stop", "prism")])
            install.assert_not_called()

    def test_no_fallback_to_other_host_on_error(self):
        state, row = mac.register()
        with (
            patch.object(mac, "wake", side_effect=ValueError("stopped")),
            patch.object(subprocess, "run") as run,
            patch.object(web, "ensure") as ensure,
        ):
            with self.assertRaises(ValueError):
                hosts.network_action(row["id"], state["revision"], "check")
            with self.assertRaises(ValueError):
                web.open_console(row)
            run.assert_not_called()
            ensure.assert_not_called()

    def test_first_install_uses_only_vm_and_stays_offline(self):
        state = {"status": "Running", "sshAddress": "127.0.0.1", "sshLocalPort": 49001}
        info = {"standard": True, "network": "missing", "ready": False}
        with (
            patch.object(mac, "instance", side_effect=[{}, state]),
            patch.object(mac, "create") as create,
            patch.object(mac.deploy, "install", return_value={"ok": True, "text": "ok"}) as install,
            patch.object(hosts, "probe", side_effect=[{"installable": True}, info]),
            patch.object(hosts, "network_action") as network,
        ):
            self.assertEqual(mac.boot(install=True), info)
            create.assert_called_once()
            self.assertEqual(install.call_args.args, (hosts.LOCAL, self.home / "install.json"))
            network.assert_not_called()

    def test_reject_non_loopback_or_missing_guest(self):
        for state in ({}, {"status": "Running", "sshAddress": "192.0.2.1", "sshLocalPort": 22}):
            with patch.object(mac, "instance", return_value=state), patch.object(hosts, "probe") as probe:
                with self.assertRaises(ValueError):
                    mac.wake()
                probe.assert_not_called()
                self.assertFalse((self.home / "ssh.conf").exists())

    def test_template(self):
        template = (mac.deploy.CLOUD / "mac.yaml").read_text()
        for field in (
            "plain: true",
            "mounts: []",
            "hostLoopback: false",
            "propagateProxyEnv: false",
            "loadDotSSHPubKeys: false",
            "forwardAgent: false",
        ):
            self.assertIn(field, template)
        self.assertNotIn("~", template)

    def test_health_action_wakes_only_local_guest(self):
        state, row = mac.register()
        with patch.object(mac, "wake", side_effect=ValueError("stopped")) as wake, \
                patch.object(subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "stopped"):
                hosts.health_action(row["id"], state["revision"])
            hosts.wake_local("remote")
            wake.assert_called_once()
            run.assert_not_called()

    def test_waits_for_preflight_without_reinstalling(self):
        running = {"status": "Running", "sshAddress": "127.0.0.1", "sshLocalPort": 49001}
        with patch.object(mac, "instance", return_value=running), \
                patch.object(mac.deploy, "install") as install, patch.object(mac.time, "sleep") as sleep, \
                patch.object(hosts, "probe", side_effect=[
                    {"standard": True, "network": "checking"},
                    {"standard": True, "network": "passed"},
                ]):
            self.assertEqual(mac.wake()["network"], "passed")
            install.assert_not_called()
            sleep.assert_called_once_with(1)

    def test_parallel_wake_waits_for_first_start(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
        waiting = threading.Event()
        release = threading.Event()

        def busy():
            waiting.set()
            release.wait(5)

        with ThreadPoolExecutor(2) as pool, patch.object(mac, "boot", return_value="ready"):
            first = pool.submit(mac.locked, busy)
            self.assertTrue(waiting.wait(2))
            try:
                with self.assertRaises(ValueError):
                    mac.locked(mac.stop)
                second = pool.submit(mac.wake)
                with self.assertRaises(FutureTimeout):
                    second.result(timeout=0.05)
            finally:
                release.set()
            first.result(timeout=2)
            self.assertEqual(second.result(timeout=2), "ready")

    def test_terminal_cli_blocks_offline_guest(self):
        info = {"status": "offline", "network": "missing"}
        with patch.object(mac, "locked", return_value=info), patch.object(hosts, "connect") as connect, \
                patch.object(mac.os, "chdir"), patch.object(mac.os, "umask"):
            with self.assertRaisesRegex(ValueError, "offline"):
                mac.main("tui")
            connect.assert_not_called()

    def test_private_guest_ssh_files_use_selected_home(self):
        mac.configure_ssh(49001)
        config = (self.home / "ssh.conf").read_text()
        self.assertIn(str(self.home / "vm/_config/user"), config)
        self.assertIn(str(self.home / "vm/prism/ssh.known_hosts"), config)
        self.assertIn("StrictHostKeyChecking yes", config)
        self.assertNotIn("~", config)


class LauncherTests(unittest.TestCase):
    def setUp(self):
        import install_prism_launchers as launcher
        self.launcher = launcher
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.project = self.base / "project"
        self.project.mkdir()

    def commands(self, args, **kwargs):
        if args[0].endswith("/swiftc"):
            Path(args[-1]).write_bytes(b"new launcher")

    def test_first_local_install_and_upgrade_keep_icon_and_directory(self):
        app = self.launcher.bundle(self.base, "mac")
        icon = self.launcher.bundle(self.base, "terminal") / "Contents/Resources/Prism.icns"
        icon.parent.mkdir(parents=True)
        icon.write_bytes(b"icon")
        with patch.object(subprocess, "run", side_effect=self.commands):
            self.launcher.upgrade(self.project, self.base, ["mac"])
            inode = app.stat().st_ino
            binary = app / "Contents/MacOS/Launcher"
            binary.write_bytes(b"old")
            self.launcher.upgrade(self.project, self.base, ["mac"])
            self.assertEqual(app.stat().st_ino, inode)
            self.assertEqual(binary.read_bytes(), b"new launcher")
            self.assertEqual((app / "Contents/Resources/Prism.icns").read_bytes(), b"icon")

    def test_rollback_all_apps_on_registration_failure(self):
        import plistlib
        apps = []
        for mode in self.launcher.APPS:
            app = self.launcher.bundle(self.base, mode)
            self.launcher.local_app(self.base, app)
            plist = app / "Contents/Info.plist"
            info = plistlib.loads(plist.read_bytes())
            info["CFBundleIdentifier"] = "local.prism.launch." + mode
            plist.write_bytes(plistlib.dumps(info))
            binary = app / "Contents/MacOS/Launcher"
            binary.write_bytes(mode.encode())
            apps.append((mode, binary))

        def fail_last(cmd, **kwargs):
            self.commands(cmd)
            if cmd[0] == self.launcher.REGISTER and cmd[-1] == self.launcher.bundle(self.base, "mac"):
                raise subprocess.CalledProcessError(1, cmd)

        with patch.object(subprocess, "run", side_effect=fail_last):
            with self.assertRaises(subprocess.CalledProcessError):
                self.launcher.upgrade(self.project, self.base, self.launcher.APPS)
        for mode, binary in apps:
            self.assertEqual(binary.read_bytes(), mode.encode())

    def test_reject_foreign_bundle_and_links_before_build(self):
        app = self.launcher.bundle(self.base, "terminal")
        self.launcher.local_app(self.base, app)
        with patch.object(subprocess, "run") as run:
            with self.assertRaises(ValueError):
                self.launcher.upgrade(self.project, self.base, ["terminal"])
            self.launcher.bundle(self.base, "mac").symlink_to(app)
            with self.assertRaises(ValueError):
                self.launcher.upgrade(self.project, self.base, ["mac"])
            run.assert_not_called()
