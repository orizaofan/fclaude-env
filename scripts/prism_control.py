"""Prism server manager client. Only fixed operations and bounded reports reach the UI."""

import ast
import base64
import concurrent.futures
import fcntl
import hashlib
import hmac
import json
import os
import plistlib
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import prism_fleet as fleet
import prism_hosts as hosts

ARCHIVES = Path.home() / ".prism-backups"
KEYS = hosts.MAC_HOME / "recovery-keys"
WATCH = hosts.STORE / "health-watch"
LAUNCH = Path.home() / "Library/LaunchAgents"
AGENT = "local.prism.health"
ACTION = {
    "overview",
    "plan",
    "apply",
    "backup",
    "verify",
    "restore",
    "validate",
    "chain",
    "trial",
    "build",
    "enable",
    "disable",
}
REASONS = {
    "profile": "部署类型不匹配，已阻止操作",
    "limits": "检查 CPU、内存、进程上限和主机余量",
    "busy": "检测到活动会话或受保护主机，已保留原配置",
    "chain": "双跳配置或连接检查失败，请检查中转服务",
    "unsafe": "文件权限或快照校验异常",
    "drift": "运行时、镜像或服务定义有变更，请先核对环境",
    "image": "基础镜像不匹配，请重新构建",
    "failed": "操作失败，请检查版本、备份和服务状态",
}
STATES = {
    "up": "在线",
    "blocked": "代理预检失败",
    "chain": "中转或本地代理离线",
    "probe": "出口检测无响应",
    "isolation": "隔离检查失败",
    "ssh": "SSH 未连接",
}
LOCAL_FILES = (hosts.MAC_HOME / "transit.py", LAUNCH / "local.prism.mac.transit.plist")


def kind(row):
    if row["alias"].lower() == hosts.LOCAL:
        return "mac" if LOCAL_FILES[0].is_file() else "cloud"
    return "gateway" if row["id"] == "legacy" or row.get("gateway") else "cloud"


def private(directory):
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    if (
        directory.is_symlink()
        or directory.stat().st_uid != os.getuid()
        or directory.stat().st_mode & 0o077
    ):
        raise ValueError()
    return directory


def request(row, action, params):
    alias = hosts.valid_alias(row["alias"])
    if kind(row) == "cloud" and action not in ("chain", "validate"):
        row["gateway"] = hosts.gateway_host(row)
    args = [
        *hosts.ssh_args(alias),
        "-T",
        "-oBatchMode=yes",
        "-oStrictHostKeyChecking=yes",
        "-oClearAllForwardings=yes",
        "-oForwardAgent=no",
        "-oConnectTimeout=10",
        alias,
        "cd ~/fclaude && python3 -B scripts/prism_ops.py",
    ]
    p = subprocess.run(
        args,
        input=json.dumps([kind(row), action, params]).encode(),
        timeout=1270
        if action == "build"
        else 280
        if action in ("backup", "verify", "restore")
        else 130,
        capture_output=True,
        check=True,
    )
    obj = json.loads(p.stdout)
    if "error" in obj:
        raise Problem(REASONS.get(obj["error"], REASONS["failed"]))
    return obj


class Problem(ValueError):
    pass


def entry_host():
    # Only the configured local SSH alias is permitted. No new destination from a form.
    tree = ast.parse(fleet.read(LOCAL_FILES[0]))
    calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.List)
        and n.elts
        and isinstance(n.elts[0], ast.Constant)
        and n.elts[0].value == "-L"
    ]
    alias = hosts.valid_alias(ast.literal_eval(calls[0].elts[-1]))
    cfg = subprocess.check_output(
        [hosts.SSH, "-G", alias], stderr=subprocess.DEVNULL, timeout=5
    )
    return next(
        x.split()[1] for x in cfg.decode().splitlines() if x.startswith("hostname ")
    )


def relay_latency():
    import socket

    try:
        host = entry_host()
        start = time.monotonic()
        with socket.create_connection((host, 443), timeout=4):
            return round(1000 * (time.monotonic() - start))
    except (
        ValueError,
        OSError,
        subprocess.SubprocessError,
        IndexError,
        StopIteration,
        SyntaxError,
    ):
        return None


def archive_dir(row):
    key = row["id"]
    if not re.fullmatch(r"(?:legacy|[a-f0-9]{16})", key):
        raise ValueError()
    return private(private(ARCHIVES) / key)


def archives(row):
    return sorted(
        p
        for p in archive_dir(row).glob("*.prism")
        if re.fullmatch(r"\d{19}\.prism", p.name)
    )


def local_archive():
    return [fleet.encode(fleet.read(p)) for p in LOCAL_FILES]


def snapshot(row, action):
    folder = archive_dir(row)
    keypath = private(KEYS) / row["id"]
    if not keypath.exists() and action == "backup":
        with keypath.open("xb") as f:
            os.fchmod(f.fileno(), 0o600)
            f.write(secrets.token_bytes(32))
    if not keypath.exists() or keypath.stat().st_mode & 0o077:
        raise Problem("未找到可用的本机恢复密钥")
    key = fleet.read(keypath)
    params = {
        "key": fleet.encode(key),
        "id": row["id"] + "-" + hashlib.sha256(row["alias"].encode()).hexdigest(),
    }
    if action == "backup":
        obj = request(row, action, params)
        body = json.dumps(
            [obj["blob"], local_archive() if kind(row) == "mac" else []]
        ).encode()
        if not 32 < len(body) < 25 << 20:
            raise ValueError()
        dest = folder / (str(time.time_ns()) + ".prism")
        fleet.replace(dest, hmac.digest(key, b"snapshot" + body, "sha256") + body)
    found = archives(row)
    if not found:
        raise Problem("尚未创建部署快照")
    raw = fleet.read(found[-1])
    if not hmac.compare_digest(
        raw[:32], hmac.digest(key, b"snapshot" + raw[32:], "sha256")
    ):
        raise Problem("快照完整性校验失败")
    params["blob"], mac = json.loads(raw[32:])
    mismatch = False
    if kind(row) == "mac":
        if len(mac) != 2 or not all(mac):
            raise ValueError()
        mismatch = mac != local_archive()
    elif mac:
        raise ValueError()
    result = request(row, "restore" if action == "restore" else "verify", params)
    if action == "restore" and mismatch:
        for p, data in zip(LOCAL_FILES, mac):
            fleet.replace(p, base64.b64decode(data, validate=True))
    title = {
        "backup": "加密备份已创建并核验",
        "verify": "隔离还原校验完成",
        "restore": "恢复完成 · 文件变更由新进程加载",
    }[action]
    lines = [
        title,
        f"还原核对 {int(result['count'])} 个文件 · {int(result['different'])} 个差异",
    ]
    for k, label in (
        ("runtime", "运行时注册"),
        ("image", "当前镜像"),
        ("units", "服务定义"),
        ("limits", "容器配额"),
    ):
        lines.append(label + ("  一致" if result[k] is True else "  有差异，未覆盖"))
    if mac:
        lines.append(
            "Mac 重连任务  "
            + (
                "已写回，重新登录加载"
                if mismatch and action == "restore"
                else "有差异"
                if mismatch
                else "一致"
            )
        )
    return lines


def watch_path(row):
    return private(WATCH) / (row["id"] + ".json")


def events(row):
    return json.loads(fleet.read(watch_path(row)) or b"{}")


def notice(label, reason):
    text = (label[:24] + " · " + reason).replace('"', "").replace("\\", "")
    subprocess.run(
        [
            "/usr/bin/osascript",
            "-e",
            "on run args",
            "-e",
            'display notification (item 1 of args) with title "Prism 棱镜"',
            "-e",
            "end run",
            text,
        ],
        timeout=10,
        capture_output=True,
        check=False,
    )


def observe(row, report, now):
    old = events(row)
    state = report["state"]
    if state not in STATES:
        raise ValueError()
    region = report.get("region", "")
    if region and not re.fullmatch("[A-Z]{2}", region):
        raise ValueError()
    epoch = int(report.get("epoch", 0))
    reason = ""
    if old.get("state") != state and (old or state != "up"):
        reason = "恢复联网" if state == "up" else STATES[state]
    elif (
        state == "up"
        and old.get("region")
        and (old["region"] != region or epoch != old.get("epoch"))
    ):
        reason = "出口地区变化" if old["region"] != region else "出口地址变化"
    log = old.get("events", [])
    alert = reason and (reason != "出口地址变化" or now - old.get("rotated", 0) > 900)
    if reason:
        log = ([[now, reason]] + log)[:20]
    result = {
        "time": now,
        "state": state,
        "region": region or old.get("region", ""),
        "epoch": epoch or old.get("epoch", 0),
        "events": log,
        "rotated": now if alert and reason == "出口地址变化" else old.get("rotated", 0),
    }
    fleet.replace(watch_path(row), json.dumps(result).encode())
    if alert:
        notice(row["label"], reason)


def sample(row):
    if not watch_path(row).with_suffix(".on").exists():
        return
    if (
        row["alias"].lower() == hosts.LOCAL
        and not (hosts.MAC_HOME / "ssh.conf").is_file()
    ):
        return
    try:
        r = request(row, "poll", {})
    except (ValueError, OSError, subprocess.SubprocessError):
        r = {"state": "ssh"}
    observe(row, r, int(time.time()))


def enable_agent():
    with (private(WATCH) / "launch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _register()


def _register():
    path = LAUNCH / (AGENT + ".plist")
    LAUNCH.mkdir(exist_ok=True)
    script = str(Path(__file__).resolve())
    data = plistlib.dumps(
        {
            "Label": AGENT,
            "ProgramArguments": ["/usr/bin/python3", "-B", script, "--poll"],
            "StartInterval": 120,
            "RunAtLoad": True,
            "ProcessType": "Background",
            "StandardOutPath": "/dev/null",
            "StandardErrorPath": "/dev/null",
        }
    )
    if path.exists() and fleet.read(path) != data:
        raise Problem("监控任务已由其他工作区管理")
    fleet.replace(path, data)
    domain = "gui/" + str(os.getuid())
    if subprocess.run(
        ["launchctl", "print", domain + "/" + AGENT], capture_output=True, check=False
    ).returncode:
        subprocess.run(
            ["launchctl", "bootstrap", domain, str(path)],
            capture_output=True,
            check=True,
        )


def versions(items):
    osname, node, tmux, claude, python, git = items
    if not re.fullmatch("(?:ubuntu|debian) [0-9.]+", osname) or not all(
        re.fullmatch("[0-9.]+[a-z]?", s) for s in items[1:]
    ):
        raise ValueError()
    return [
        osname + " · Node " + node + " · tmux " + tmux,
        "Claude " + claude + " · Python " + python + " · Git " + git,
    ]


def quota(v):
    return "{:g} 核 / {:d} MiB / {:d} PID".format(*v)


def overview(row, obj, latency):
    path = obj["path"]
    region = path["region"]
    if region and not re.fullmatch("[A-Z]{2}", region):
        raise ValueError()
    k = kind(row)
    name = {
        "mac": "Mac → 香港中转 → 台湾家宽",
        "cloud": "VPS → 单跳代理",
        "gateway": "主机 → 独立网关",
    }[k]
    lines = [name + " · " + STATES[path["state"]]]
    if k == "mac":
        lines.append(
            "香港 TCP  "
            + (f"{latency:d} ms" if latency is not None else "未测得")
            + " · SSH "
            + ("就绪" if path["relay"] else "未就绪")
            + " · 代理 "
            + ("监听中" if path["local"] else "关闭")
        )
    lines.append(
        "沙箱 HTTPS  " + (f"{region} · {path['latency']:d} ms" if region else "未测得")
    )
    rs = obj["resources"]
    lines.extend(
        [
            "当前用量  {:.1f}% CPU / {:d} MiB / {:d} PID".format(*rs["usage"]),
            "当前上限  " + quota(rs["limits"]),
        ]
    )
    if rs["plan"]:
        lines.append("已保存配额  " + quota(rs["plan"]))
    lines.append(
        "统一镜像  "
        + {
            "missing": "未构建",
            "active": "运行中",
            "staged": "已准备 · 现有容器未切换",
        }[obj["base"]]
    )
    lines += versions(obj["tools"])
    found = archives(row)
    lines.append(
        "快照  "
        + (
            time.strftime("%m-%d %H:%M", time.localtime(found[-1].stat().st_mtime))
            if found
            else "尚未备份"
        )
    )
    hist = events(row)
    running = (
        watch_path(row).with_suffix(".on").exists()
        and time.time() - hist.get("time", 0) < 300
    )
    lines.append(
        "监控  "
        + ("每 2 分钟 · " + STATES[hist["state"]] if running else "未启用或采样过期")
    )
    for t, reason in hist.get("events", [])[:3]:
        if reason in list(STATES.values()) + [
            "恢复联网",
            "出口地址变化",
            "出口地区变化",
        ]:
            lines.append(
                time.strftime("%m-%d %H:%M", time.localtime(t)) + "  " + reason
            )
    return lines


def manage(key, revision, action, params=None):
    state = hosts.snapshot()
    row = hosts.find(state, key)
    if type(revision) != int or state["revision"] != revision or action not in ACTION:
        raise Problem("请刷新服务器列表")
    if action in ("validate", "chain") and kind(row) != "mac":
        raise Problem("双跳仅适用于本机")
    params = params or {}
    try:
        if action in ("enable", "disable"):
            marker = watch_path(row).with_suffix(".on")
            if action == "disable":
                marker.unlink(missing_ok=True)
                return ["已暂停此服务器的监控"]
            fleet.replace(marker, b"1")
            enable_agent()
            return ["已启用每 2 分钟检查和状态变化通知"]
        if not (
            kind(row) == "mac"
            and action == "overview"
            and (hosts.MAC_HOME / "ssh.conf").is_file()
        ):
            hosts.wake_local(row["alias"])
        if action in ("backup", "verify", "restore"):
            return snapshot(row, action)
        payload = {}
        if action in ("validate", "chain"):
            payload = {k: params.get(k, "") for k in ("entry", "exit")}
            if payload["entry"]:
                addr = urlsplit(payload["entry"])
                if addr.hostname != entry_host() or (addr.port or 443) != 443:
                    raise Problem("中转必须匹配 Mac 已固定的香港 SSH 目标及端口")
        if action in ("plan", "apply", "trial") and params.get("values") is not None:
            payload = {"values": params["values"]}
        obj = request(row, action, payload)
        if action == "overview":
            return overview(row, obj, relay_latency() if kind(row) == "mac" else None)
        if action in ("trial", "build"):
            return ["隔离试跑通过，无工作区挂载"] + versions(obj["tools"])
        if action in ("chain", "validate"):
            return [
                {
                    "validated": "双跳配置已验证，未更改线路",
                    "saved": "双跳已更新，预检通过",
                }[obj["result"]]
            ]
        return [
            ("已保存并试跑，当前配额未改变" if action == "plan" else "已应用配额"),
            quota(obj["values"]),
        ]
    except Problem:
        raise
    except (
        ValueError,
        KeyError,
        TypeError,
        OSError,
        IndexError,
        OverflowError,
        AttributeError,
        subprocess.SubprocessError,
    ):
        raise Problem("操作未确认，请检查 SSH、部署版本及本机备份") from None


if __name__ == "__main__" and sys.argv[1:] == ["--poll"]:
    with concurrent.futures.ThreadPoolExecutor(3) as pool:
        list(pool.map(sample, hosts.snapshot()["servers"]))
