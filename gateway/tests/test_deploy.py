"""Standard deployment tests. Never connect to an SSH host or a real Docker daemon."""
import fcntl
import io
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import prism_deploy as deploy
import prism_hosts as hosts
import prism_picker as picker


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        store = patch.object(hosts, "STORE", self.root)
        store.start()
        self.addCleanup(store.stop)
        (self.root / "studio-host").write_text("original")
        self.row = hosts.change("add", 0, alias="fresh")["servers"][-1]
        self.key = self.row["id"]
        self.path = deploy.path_for(self.key)
        self.path.parent.mkdir()

    def executable(self, name, body):
        file = self.root / name
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_text("#!/bin/sh\nset -eu\n" + body)
        file.chmod(0o700)
        return str(file)

    def test_protected_target_revision_and_mutual_exclusion(self):
        with patch.object(subprocess, "Popen") as spawn:
            for key, revision in [("legacy", 1), ("../other", 1), (self.key, 0), (self.key, True)]:
                with self.assertRaises(ValueError):
                    deploy.start(key, revision)
            with self.path.with_suffix(".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                deploy.publish(self.path, "build", active=True)
                self.assertTrue(deploy.status(self.key)["active"])
                for action in ("remove", "edit"):
                    with self.assertRaises(ValueError):
                        hosts.change(action, 1, self.key, "other")
                with self.assertRaises(ValueError):
                    deploy.start(self.key, 1)
            spawn.assert_not_called()
        self.assertIn("中断", deploy.status(self.key)["text"])

    def test_tui_requires_confirmation_and_uses_selected_id(self):
        keys = iter(["p", picker.curses.KEY_DOWN, picker.curses.KEY_F7, "\x1b", "p", "\n", "q"])
        win = Mock()
        win.getmaxyx.return_value = (24, 92)
        win.get_wch.side_effect = lambda: next(keys)
        with patch.object(picker.curses, "curs_set"), patch.object(hosts, "probe", return_value={
                "online": False, "status": "off"}), patch.object(deploy, "start") as start:
            picker.picker(win)
        start.assert_called_once_with(self.key, 1)

    def test_runtime_selection_and_health_modes(self):
        win = Mock()
        win.getmaxyx.return_value = (24, 96)
        win.get_wch.side_effect = ["g", "\n"]
        self.assertEqual(picker.confirm_deploy(win, self.row), "prism-runsc")
        win.get_wch.side_effect = ["g", "\n"]
        self.assertEqual(picker.confirm_deploy(win, self.row, existing=True), "runc")
        win.get_wch.side_effect = ["3", "\n", "q"]
        pool = Mock()
        pool.submit.return_value.done.return_value = False
        picker.health_dialog(win, self.row, 1, pool)
        pool.submit.assert_called_once_with(hosts.health_action, self.key, 1, "prism-runsc")
        with patch.object(subprocess, "run") as run:
            for mode in ("unknown", "runc; echo", "", True):
                with self.assertRaises(ValueError):
                    hosts.health_action(self.key, 1, mode)
                with self.assertRaises(ValueError):
                    deploy.start(self.key, 1, mode)
            with self.assertRaises(ValueError):
                hosts.health_action("legacy", 1)
            run.assert_not_called()
            run.return_value.stdout = b"untrusted message"
            with self.assertRaises(ValueError):
                hosts.health_action(self.key, 1, "runc")
            run.return_value.stdout = b"runc automatic recovery confirmed"
            self.assertIn("自动恢复", hosts.health_action(self.key, 1, "runc")[-1])

    def test_only_recognized_events_and_completed_verification_count(self):
        for events, code, ok in [
                ("check conflict", 1, False), ("build", 0, False),
                ("verify auth configured done", 1, False),
                ("verify done", 0, False), ("verify login unconfigured done", 0, True)]:
            ssh = self.executable("fake-ssh", """
                cat >/dev/null
                echo 'Private data: not-for-storage'
                echo 'PRISM unknown-event'
                for event in """ + events + """; do echo "PRISM $event"; done
                exit """ + str(code))
            with patch.object(hosts, "SSH", ssh):
                result = deploy.install("fresh", self.path)
            self.assertEqual(result["ok"], ok)
            self.assertNotIn("not-for-storage", self.path.read_text())
            self.assertEqual(self.path.stat().st_mode & 0o077, 0)
        self.assertIn("待登录", result["text"])
        self.assertIn("翻译未配置", result["text"])

    def test_bundle_and_real_loopback_console(self):
        # Exercise the shipped CLI and HTTP server in an otherwise empty tree.
        # Substitute Docker and tmux only. Never read local translator secrets.
        with tarfile.open(fileobj=io.BytesIO(deploy.package())) as tar:
            for item in tar:
                self.assertTrue(item.isfile())
                self.assertFalse(item.name.startswith("/") or ".." in item.name)
                self.assertFalse(any(s in item.name for s in (".runtime", ".env", "gateway", "profiles", ".ssh")))
                self.assertEqual(item.uid, 0)
                self.assertEqual(item.uname, "")
                file = self.root / item.name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(tar.extractfile(item).read())
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = str(sock.getsockname()[1])
        cli = self.root / "scripts/fclaude.py"
        cli.write_text(cli.read_text().replace("18083", port))
        self.executable("bin/tmux", "exit 0")
        self.executable("bin/docker", """
            case "$1 $*" in
                *'prism_wire.py isolation'*) echo isolated ;;
                inspect*) echo 'running|false|runc' ;;
                *'claude auth status'*) exit 1 ;;
                *'tmux has-session'*) exit 1 ;;
                *'python3 -c'*) echo '{}' ;;
                *'bash -lc'*) exit 0 ;;
                *) exit 1 ;;
            esac""")
        env = dict(PATH=str(self.root / "bin") + ":/usr/bin:/bin", HOME=str(self.root))
        python = [sys.executable, "-B"]
        args = ["scripts/airlock_server.py", "--profile-name", "prism-standard",
                "--projects-dir", ".runtime/home/.claude/projects", "--bind-port", port,
                "--token-file", ".runtime/airlock/token", "--mirror-log", ".runtime/airlock/mirror.jsonl"]
        with subprocess.Popen(python + args, cwd=self.root, env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as server:
            try:
                for _ in range(100):
                    if server.poll() is not None:
                        self.fail(server.stderr.read().decode()[-400:])
                    if (self.root / ".runtime/airlock/token").exists():
                        break
                    time.sleep(0.04)
                result = subprocess.run(python + [str(cli), "verify"], cwd=self.root, env=env,
                                        text=True, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, 0, result.stderr[-400:])
                self.assertEqual(result.stdout.splitlines(), ["login", "unconfigured"])
            finally:
                server.terminate()

    def test_worker_persists_after_picker_process_exits(self):
        # Isolate the worker's module root and substitute SSH before launching it.
        scripts = self.root / "scripts"
        scripts.mkdir()
        (self.root / "gateway").mkdir()
        shutil.copy(ROOT / "gateway/vless_to_xray.py", self.root / "gateway")
        ssh = self.executable("ssh", """
            cat >/dev/null
            echo 'PRISM verify'
            sleep 0.4
            echo 'PRISM login'
            echo 'PRISM unconfigured'
            echo 'PRISM done'""")
        for name in deploy.FILES + ("prism_cloud/cli.py", "prism_cloud/install.sh",
                                   "prism_cloud/Dockerfile", "prism_hosts.py", "prism_deploy.py"):
            (scripts / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(deploy.HERE / name, scripts / name)
        module = scripts / "prism_hosts.py"
        module.write_text(module.read_text().replace('"/usr/bin/ssh"', repr(ssh)))
        (self.root / ".runtime").mkdir()
        shutil.copy(self.root / "prism-servers.json", self.root / ".runtime")
        subprocess.run([sys.executable, "-B", "-c",
                        "import prism_deploy as d,sys; d.start(sys.argv[1],1)", self.key],
                       cwd=scripts, check=True, timeout=5)
        with patch.object(hosts, "STORE", self.root / ".runtime"):
            self.assertTrue(deploy.status(self.key)["active"])
            for _ in range(100):
                if not deploy.status(self.key)["active"]:
                    break
                time.sleep(0.05)
            self.assertTrue(deploy.status(self.key)["ok"], deploy.status(self.key))

    def test_bootstrap_with_simulated_sudo_and_rollback(self):
        # Run the actual tar processing, install and EXIT traps in a private tree.
        # All host-level actions are replaced, including apt, Docker and systemd.
        source = (deploy.CLOUD / "install.sh").read_text()
        head = source.split("step check\n")[0]
        tail = source[source.index('project="$HOME/fclaude"'):]
        sandbox = r'''
        step check
        account=example
        test -n "$HOME" && test -d "$HOME" && test -f "$HOME/fixture" || exit 99
        flock() { return 0; }
        systemctl() { [[ $1 != cat ]]; }
        docker() { return 1; }
        df() { printf 'header\none two three 9999999\n'; }
        dpkg-query() { return 1; }
        python3() { return 0; }
        timeout() {
            [[ $MODE != fail ]] || return 1
            if [[ $* == *prism_health.py* ]]; then echo offline; return 0; fi
            printf 'login\nunconfigured\n'
        }
        mv() {
            if [[ $1 == -T ]]; then shift 2; fi
            command mv "$@"
        }
        admin() {
            echo "$*" >> "$HOME/actions"
            case "$1 ${2:-}" in
                "docker container") return 1 ;;
                "docker build") echo fixture > "$6" ;;
                "docker create") echo fixture-id ;;
                "docker rm") test "$4" = fixture-id ;;
                "sh -c") cat > "$dest" ;;
                "cat "*) command cat "$2" ;;
                "rm "*) command rm "$dest" ;;
            esac
        }
        '''
        if not shutil.which("sha256sum"):
            sandbox += 'sha256sum() { shasum -a 256 "$@"; }\n'
        tail = tail.replace("/etc/systemd/system/", "$HOME/").replace("/usr/bin/docker", "/bin/sh")
        tail = tail.replace("(echo >/dev/tcp/127.0.0.1/18083)", "false").replace("$EUID", "1001")
        tail = tail.replace("(( EUID == 0 ))", "false")
        script = head + sandbox + tail
        payload = deploy.package()
        import hashlib
        script = script.replace("__SHA256__", hashlib.sha256(payload).hexdigest())
        for mode in ("fail", "success", "conflict", "corrupt", "gvisor"):
            success = mode in ("success", "gvisor")
            runtime = "prism-runsc" if mode == "gvisor" else "runc"
            home = self.root / mode
            home.mkdir()
            (home / "fixture").touch()
            project = home / "fclaude"
            service = home / "prism-console.service"
            if mode == "conflict":
                project.mkdir()
                (project / "original").touch()
            result = subprocess.run(["bash", "-c", script.replace("__RUNTIME__",runtime)], input=payload if mode != "corrupt" else b"bad",
                                    env={"HOME": str(home), "MODE": mode}, capture_output=True, timeout=10)
            with self.subTest(mode=mode):
                self.assertEqual(result.returncode == 0, success, result.stdout)
                self.assertEqual(service.exists(), success)
                if mode == "conflict":
                    self.assertTrue((project / "original").exists())
                    self.assertFalse((home / "actions").exists())
                elif mode == "corrupt":
                    self.assertFalse(project.exists())
                    self.assertNotIn(b"PRISM packages", result.stdout)
                elif mode == "fail":
                    self.assertIn(b"PRISM verify", result.stdout)
                    self.assertFalse(project.exists())
                    self.assertIn("docker rm -f fixture-id", (home / "actions").read_text())
                    self.assertTrue(list(home.glob(".prism-install.*/recovery/scripts/fclaude.py")))
                else:
                    self.assertIn(b"PRISM done", result.stdout)
                    self.assertIn(b"PRISM offline", result.stdout)
                    self.assertIn("docker create --runtime " + runtime, (home / "actions").read_text())
                    self.assertEqual("prism_runsc.py" in (home / "actions").read_text(), mode == "gvisor")
                    self.assertTrue((project / ".prism-standard-v1").exists())
                    self.assertIn("sudo -n", (project / "bin/docker").read_text())
                    self.assertIn("User=example", service.read_text())
                    self.assertIn("apt-get", (home / "actions").read_text())

    def test_installer_syntax_and_standard_probe(self):
        subprocess.run(["bash", "-n", deploy.CLOUD / "install.sh"], check=True)
        flags = dict(standard=True, docker=True, tmux=True, cli=True, sandbox=True,
                     service=True, translation=False, network="passed", count=0)
        with patch.object(subprocess, "run", return_value=Mock(returncode=0, stdout=json.dumps(flags).encode())):
            result = hosts.probe("fresh")
            self.assertTrue(result["ready"])
            self.assertIn("翻译未配置", result["status"])
        flags.pop("network")
        with patch.object(subprocess, "run", return_value=Mock(returncode=0, stdout=json.dumps(flags).encode())):
            self.assertFalse(hosts.probe("fresh")["ready"])


if __name__ == "__main__":
    unittest.main()
