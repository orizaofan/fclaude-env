"""Mac-side one-shot Prism installer. The picker never accepts shell commands."""
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import selectors
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time

import prism_hosts as hosts

HERE = Path(__file__).resolve().parent
CLOUD = HERE / "prism_cloud"
FILES = (
    "airlock_core.py", "airlock_server.py", "airlock_ui.html", "studio_console.py",
    "studio_terminal.py", "prism_sessions.py", "prism_tty.py", "prism_editor.py",
    "terminal_mirror.py", "console.css", "console.js", "console.html", "prism.js",
    "prism_ops.py", "prism_fleet.py", "prism_health.py", "prism_trial.py", "prism_runsc.py", "prism_cloud/model.py",
    "prism_network.py", "prism_wire.py", "prism_xray.py",
    "vendor/xterm-5.5.0/LICENSE", "vendor/xterm-5.5.0/xterm.css",
    "vendor/xterm-5.5.0/xterm.js", "vendor/addon-fit-0.10.0/LICENSE",
    "vendor/addon-fit-0.10.0/addon-fit.js",
)
STAGES = {
    "queued": "连接 SSH", "check": "检查系统和已有服务", "upload": "校验安装包",
    "packages": "安装 Docker、Python 和 tmux", "build": "构建 Claude Code 镜像",
    "start": "启动容器和 Prism", "verify": "验收终端、会话与 Web 授权",
}
ERRORS = {
    "os": "需要 Ubuntu 22.04 / 24.04 或 Debian 12 / 13，systemd，x86_64 或 ARM64",
    "runtime": "无法启用标准 gVisor，已停止，未回退到 runc",
    "health": "完整验收未通过，请在服务器管理中查看健康检查",
    "account": "请使用常规 Linux 用户名和可写的主目录",
    "privilege": "需要 root 或免密 sudo 权限",
    "busy": "目标机正在部署，请稍后重试",
    "conflict": "检测到已有项目、容器、服务或端口占用，已停止",
    "docker": "现有 Docker 不可用，请检查服务",
    "space": "可用磁盘空间不足 4 GiB",
    "timeout": "等待超时，请刷新服务器状态后重试",
    "interrupted": "部署中断，请刷新服务器状态后重试",
    "queued": "SSH 未连接，请检查免密登录和主机密钥",
    "check": "预检失败，请检查系统及权限",
    "upload": "传输或校验失败，请重试",
    "packages": "安装失败，请检查 apt 源、软件包锁和权限",
    "build": "构建失败，请检查 Docker Hub、apt 和 npm 连通性",
    "start": "启动失败，请检查 Docker 和 systemd",
    "verify": "验收失败，请检查 Prism 服务和容器状态",
}


def package():
    entries = {"scripts/" + f: HERE / f for f in FILES}
    entries["scripts/prism_base.Dockerfile"] = CLOUD / "Dockerfile"
    entries["scripts/vless_to_xray.py"] = HERE.parent / "gateway/vless_to_xray.py"
    entries.update({"scripts/fclaude.py": CLOUD / "cli.py", "image/Dockerfile": CLOUD / "Dockerfile"})
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for name, path in entries.items():
            if path.resolve() != path or not path.is_file():
                raise ValueError("安装包有缺失或符号链接")
            content = path.read_bytes()
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o600
            tar.addfile(info, io.BytesIO(content))
    return data.getvalue()


def path_for(key):
    if not re.fullmatch("[0-9a-f]{16}", key):
        raise ValueError("仅允许部署到新添加的服务器")
    return hosts.STORE / "deploy" / key


def publish(path, code, *, active=False, auth=False, translation=False, checks=()):
    if active:
        text = f"{list(STAGES).index(code)+1}/{len(STAGES)} · {STAGES[code]}…"
    elif code == "done":
        text = ("标准版基础验收通过 · " + ("Claude 已登录" if auth else "Claude 待登录")
                + (" · 翻译已配置" if translation else " · 翻译未配置"))
        if "offline" in checks:
            text += " · 已验证断网，在线功能未测"
        elif "complete" in checks:
            text += " · 隔离、代理、对话、识图、翻译通过"
        elif "partial" in checks:
            text += " · 仅验证已配置的功能"
        else:
            text += " · 未做完整验收"
    else:
        text = ERRORS[code]
    data = dict(active=active, ok=code == "done", text=text)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(data, f)
    os.replace(f.name, path)
    return data


def status(key):
    if key == "legacy":
        return None
    path = path_for(key)
    try:
        result = json.loads(path.read_text())
        if result["active"]:
            with path.with_suffix(".lock").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    return result
                result = json.loads(path.read_text())
                if result["active"]:
                    return publish(path, "interrupted")
        return result
    except FileNotFoundError:
        return None


def validate_runtime(runtime):
    if runtime not in ("runc", "prism-runsc"):
        raise ValueError("无效运行时")
    return runtime


def start(key, revision, runtime="runc"):
    validate_runtime(runtime)
    with (hosts.STORE / "prism-servers.lock").open("a") as registry:
        fcntl.flock(registry, fcntl.LOCK_EX)
        state = hosts.snapshot()
        hosts.find(state, key)
        if type(revision) is not int or revision != state["revision"]:
            raise ValueError("服务器列表已更新，请刷新后重试")
        path = path_for(key)
        path.parent.mkdir(mode=0o700, exist_ok=True)
        with path.with_suffix(".lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("正在部署，请勿重复操作") from None
            result = publish(path, "queued", active=True)
            try:
                subprocess.Popen([sys.executable, "-B", str(Path(__file__).resolve()), key, runtime],
                                 pass_fds=(lock.fileno(),), start_new_session=True,
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
            except OSError:
                return publish(path, "interrupted")
            return result


def events(proc, deadline):
    # Keep only bounded, complete records. Discard SSH banners and arbitrary output.
    with selectors.DefaultSelector() as sel:
        sel.register(proc.stdout, selectors.EVENT_READ)
        buf = b""
        while time.monotonic() < deadline and sel.select(max(0, deadline - time.monotonic())):
            chunk = os.read(proc.stdout.fileno(), 4096)
            if not chunk:
                return
            parts = (buf + chunk).split(b"\n")
            buf = parts.pop()[:128]
            for line in parts:
                if re.fullmatch(rb"PRISM [a-z]+", line):
                    yield line[6:].decode()
    raise subprocess.TimeoutExpired("ssh", 1800)


def install(alias, path, runtime="runc", *, progress=None):
    bundle = package()
    command = (CLOUD / "install.sh").read_text().replace("__SHA256__", hashlib.sha256(bundle).hexdigest())
    command = command.replace("__RUNTIME__", validate_runtime(runtime))
    args = [*hosts.ssh_args(alias), "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oClearAllForwardings=yes", "-oForwardAgent=no", "-oConnectTimeout=10",
            "-oServerAliveInterval=15", "-oServerAliveCountMax=3",
            hosts.valid_alias(alias), "bash -c " + shlex.quote(command)]
    stage = "queued"
    flags = set()
    deadline = time.monotonic() + 1800
    with tempfile.TemporaryFile() as f:
        f.write(bundle)
        f.seek(0)
        with subprocess.Popen(args, stdin=f, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as proc:
            try:
                for code in events(proc, deadline):
                    if code in STAGES:
                        stage = code
                        publish(path, stage, active=True)
                        if progress:
                            progress(STAGES[stage])
                    elif code in ERRORS:
                        stage = code
                    elif code in {"auth", "login", "configured", "unconfigured", "done", "offline", "complete", "partial"}:
                        flags.add(code)
                rc = proc.wait(timeout=max(0, deadline - time.monotonic()))
            finally:
                if proc.poll() is None:
                    proc.kill()
    if (rc == 0 and stage == "verify" and "done" in flags
            and len(flags & {"auth", "login"}) == len(flags & {"configured", "unconfigured"}) == 1):
        return publish(path, "done", auth="auth" in flags, translation="configured" in flags, checks=flags)
    return publish(path, stage)


if __name__ == "__main__":
    key = sys.argv[1]
    target = path_for(key)
    try:
        install(hosts.find(hosts.snapshot(), key)["alias"], target, runtime=sys.argv[2])
    except subprocess.TimeoutExpired:
        publish(target, "timeout")
    except Exception:
        publish(target, "interrupted")
