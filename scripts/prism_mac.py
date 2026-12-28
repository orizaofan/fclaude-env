"""Prism for macOS. Manage one private Lima VM without changing ~/.ssh or Docker contexts."""

import fcntl
import getpass
import hashlib
import json
import os
import platform
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import prism_deploy as deploy
import prism_hosts as hosts

HOME = hosts.MAC_HOME
VM = HOME / "vm"
VERSION = "2.3.2"
LIMA = HOME / ("lima-" + VERSION) / "bin/limactl"
DEBIAN = "20261217-2695"
RELEASES = {
    "arm64": (
        "arm64",
        "40fcf4757d218735382c25ac69b82eb6cff87e85f55eb476352372080d92cf51",
        "b8b49b5b4aff738e0909652086de4d17c6f4018ea936e6ad415136a490315bf40a7b2e6b70dab81fc28f1dac462a88335d1334de02868a28ced292aa66308fa4",
    ),
    "x86_64": (
        "amd64",
        "ee8fdd7001c04ae27056b212cef451a5453fa9533858a2d74773dc8a179f9f6f",
        "f06282cbd7cff52406d93e1bf205ec41c0d841bbac9664fc32044b148bb96033fff736655b5dff045f887927c41973ba7a697198af8ed6a6bca4ff38872f9ef9",
    ),
}


def lima(*args, timeout=60):
    env = {
        "HOME": str(Path.home()),
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "LIMA_HOME": str(VM),
        "LC_ALL": "en_US.UTF-8",
    }
    result = subprocess.run(
        [LIMA, "--tty=false", *args],
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        text=True,
        timeout=timeout,
    )
    if result.returncode:
        detail = result.stderr.strip().splitlines()
        raise ValueError("虚拟机操作失败 · " + (detail[-1] if detail else args[0]))
    return result.stdout.strip()


def instance():
    if not (VM / "prism/lima.yaml").is_file():
        return {}
    return json.loads(lima("list", "--json", "prism"))


def configure_ssh(port):
    if type(port) is not int or not 1 <= port <= 65535:
        raise ValueError("本机虚拟机 SSH 端口无效")
    # OpenSSH expands ~ using the login account even under an isolated HOME.
    path = str(VM)
    if any(c in path for c in ('\n', '\r', '"', '\\', '$', '%')):
        raise ValueError("本机虚拟机路径不能安全写入 SSH 配置")
    with tempfile.NamedTemporaryFile(mode="w", dir=HOME, delete=False) as f:
        f.write(f"""Host {hosts.LOCAL}
    HostName 127.0.0.1
    Port {port}
    User prism
    IdentityFile "{path}/_config/user"
    IdentitiesOnly yes
    IdentityAgent none
    ForwardAgent no
    BatchMode yes
    HostKeyAlias lima-prism
    UserKnownHostsFile "{path}/prism/ssh.known_hosts"
    GlobalKnownHostsFile /dev/null
    StrictHostKeyChecking yes
""")
    os.replace(f.name, HOME / "ssh.conf")


def download(url, path, expected):
    print("正在下载并校验", path.name, flush=True)
    with tempfile.TemporaryDirectory(dir=HOME) as staging:
        part = Path(staging) / "download"
        subprocess.run(
            [
                "/usr/bin/curl",
                "-q",
                "-fL",
                "--proto",
                "=https",
                "--retry",
                "3",
                "--connect-timeout",
                "20",
                "--max-time",
                "1800",
                "-#",
                "-o",
                str(part),
                url,
            ],
            check=True,
        )
        digest = hashlib.new("sha256" if len(expected) == 64 else "sha512")
        with part.open("rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        if digest.hexdigest() != expected:
            raise ValueError("下载文件校验失败，已停止安装")
        os.rename(part, path)


def create():
    arch = platform.machine()
    if sys.platform != "darwin" or arch not in RELEASES:
        raise ValueError("需要支持 Apple 虚拟化的 Mac")
    guest, runtime_hash, image_hash = RELEASES[arch]
    if not LIMA.exists():
        url = (
            f"https://github.com/lima-vm/lima/releases/download/v{VERSION}/"
            f"lima-{VERSION}-Darwin-{arch}.tar.gz"
        )
        with tempfile.TemporaryDirectory(dir=HOME) as tmp:
            tar = Path(tmp) / "lima.tgz"
            download(url, tar, runtime_hash)
            stage = Path(tmp) / "runtime"
            stage.mkdir()
            subprocess.run(["/usr/bin/tar", "xzf", tar, "-C", stage], check=True)
            os.rename(stage, LIMA.parents[1])
    url = (
        f"https://cloud.debian.org/images/cloud/bookworm/{DEBIAN}/debian-12-generic-{guest}-{DEBIAN}.qcow2"
    )
    with tempfile.TemporaryDirectory(dir=HOME) as tmp:
        image = Path(tmp) / "debian.qcow2"
        download(url, image, image_hash)
        template = (deploy.CLOUD / "mac.yaml").read_text()
        config = Path(tmp) / "prism.yaml"
        config.write_text(template.replace("IMAGE_PATH", json.dumps(str(image))))
        lima("start", "--name=prism", str(config), timeout=600)


def boot(install=False):
    state = instance()
    if not state:
        if not install:
            raise ValueError("请先双击「棱镜本机.command」安装")
        create()
    elif state["status"] == "Stopped":
        print("正在启动棱镜本机沙箱…", flush=True)
        lima("start", "prism", timeout=300)
    if state.get("status") != "Running":
        state = instance()
    if state.get("status") != "Running" or state.get("sshAddress") != "127.0.0.1":
        raise ValueError("本机连接未就绪")
    configure_ssh(state["sshLocalPort"])
    # systemd and Docker can still be starting when Lima reports Running.
    for attempt in range(30):
        info = hosts.probe(hosts.LOCAL)
        if install and info.get("installable"):
            print("本机安装 Prism 标准版，使用 Docker 和代理隔离，不含内置 MITM。", flush=True)
            result = deploy.install(
                hosts.LOCAL, HOME / "install.json", progress=lambda text: print("  ·", text, flush=True)
            )
            print(result["text"])
            if not result["ok"]:
                raise ValueError("未完成安装，请检查上方提示后重试")
            install = False
            continue
        if info.get("standard"):
            if info.get("network") == "checking" and attempt < 29:
                time.sleep(1)
                continue
            if not info.get("network"):
                raise ValueError(info["status"])
            return info
        if info.get("installable"):
            break
        if not info["online"] and info["status"].startswith(("SSH 认证", "请手动核验")):
            raise ValueError(info["status"])
        time.sleep(1)
    raise ValueError("本机服务未就绪，请重新运行「棱镜本机.command」检查安装")


def locked(action, *, wait=0):
    HOME.mkdir(mode=0o700, exist_ok=True)
    if HOME.is_symlink() or HOME.stat().st_uid != os.getuid() or HOME.stat().st_mode & 0o077:
        raise ValueError("需要本人专用的 ~/.prism-mac 目录，权限 0700")
    with (HOME / "vm.lock").open("a") as lock:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ValueError("正在启动或安装本机沙箱，请稍后再试") from None
                time.sleep(0.25)
        return action()


def wake():
    # Web and Terminal can open together. The second reuses the first boot.
    return locked(boot, wait=320)


def register():
    state = hosts.snapshot()
    for row in state["servers"]:
        if row["alias"].lower() == hosts.LOCAL:
            return state, row
    state = hosts.change("add", state["revision"], alias=hosts.LOCAL, name="本机沙箱 · Mac")
    return state, state["servers"][-1]


def stop():
    if instance().get("status") == "Running":
        lima("stop", "prism", timeout=180)
    if instance().get("status") not in ("Stopped", None):
        raise ValueError("未确认本机沙箱已停止")
    (HOME / "ssh.conf").unlink(missing_ok=True)
    print("本机已停止，工作区与配置已保留。")


def main(action):
    os.chdir(hosts.ROOT)
    os.umask(0o077)
    if action == "wake":
        wake()
        return
    if action == "stop":
        return locked(stop)
    if action == "status":
        if instance().get("status") == "Running":
            print(hosts.probe(hosts.LOCAL)["status"])
        else:
            print("本机未运行")
        return
    if action not in ("menu", "start", "tui", "web", "proxy", "check"):
        raise ValueError("用法：棱镜本机.command [start|status|tui|web|proxy|check|stop]")
    info = locked(lambda: boot(install=True))
    state, row = register()
    print("  ◢  Prism 棱镜    /    本机沙箱 · Mac\n")
    print("  " + info["status"])
    if action == "start":
        return
    while True:
        op = action
        if action == "menu":
            print("\n  1  棱镜终端      2  Web 控制台      3  设置代理")
            print("  4  网络预检      5  清除代理        6  关闭本机沙箱")
            print("  Q  退出菜单，保留后台运行\n")
            key = input("  请选择 › ").strip().lower()
            if key == "q":
                return
            op = {"1": "tui", "2": "web", "3": "proxy", "4": "check", "5": "clear", "6": "stop"}.get(key)
            if not op:
                continue
        if op == "tui":
            current = hosts.probe(hosts.LOCAL) if action == "menu" else info
            if current.get("network") != "passed":
                if action != "menu":
                    raise ValueError(current["status"] + "。请先在本机菜单设置代理并预检。")
                print("  " + current["status"] + "。请先选 3 设置代理，或选 4 重新预检。")
                continue
        if op in ("web", "tui"):
            return hosts.connect(op, row)
        if op == "stop":
            if input("将结束本机会话，保留文件。输入 yes 确认 › ") == "yes":
                return locked(stop)
            continue
        value = ""
        if op == "proxy":
            print("  支持 VLESS、SS-2022、HTTP(S)、SOCKS5。仅保存在本机虚拟机中。")
            if not sys.stdin.isatty():
                raise ValueError("请在终端中输入代理")
            value = getpass.getpass("  代理 URL（隐藏输入，留空取消）› ").strip()
            if not value:
                if action == "menu":
                    continue
                return
        if op == "clear" and input("清除代理并断网，输入 yes 确认 › ") != "yes":
            continue
        try:
            print(hosts.network_action(row["id"], state["revision"], "set" if op == "proxy" else op, value))
        except ValueError as exc:
            if action != "menu":
                raise
            print(exc)
        finally:
            value = ""
        if action != "menu":
            return


if __name__ == "__main__":
    try:
        main(sys.argv[1] if len(sys.argv) > 1 else "menu")
    except (EOFError, KeyboardInterrupt):
        sys.exit(130)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit("棱镜本机 · " + str(exc))
