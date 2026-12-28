"""Prism management over SSH. Only release files and fixed status codes cross hosts."""

import base64
import fcntl
import hashlib
import json
import os
import platform
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

COMMON = (
    "airlock_core.py",
    "airlock_server.py",
    "airlock_ui.html",
    "studio_console.py",
    "studio_terminal.py",
    "prism_sessions.py",
    "prism_tty.py",
    "prism_editor.py",
    "terminal_mirror.py",
    "console.css",
    "console.js",
    "console.html",
    "prism.js",
    "prism_health.py",
    "prism_fleet.py",
    "prism_ops.py",
    "prism_base.Dockerfile",
)
STANDARD = ("prism_model.py", "prism_runsc.py", "prism_trial.py", "prism_network.py")
# Previous distributed files predating release manifests. Unknown edits are protected.
BASE = {
    "prism_trial.py": "8fe36e60cb5e3205b2aeb727b3a46d4c8eea0eb3458806ba1f258dad250e2846",
    "prism_runsc.py": "6b485e072fd4f4c4ad212e11890398b1deaa5098faeaff206038a3abaafeb49a",
    "airlock_server.py": "c943558466dd0d39fd408a92b37d94770b559d667b1248c4cb59db9fd4b81ffa",
    "studio_terminal.py": "d61a39fb52430661c282c98a365dcf1c2e0767fa41e9560b7ea2a60ede5ed16e",
    "console.js": "80726ea2dc2243fa19f181577af8787f3de5ed568ddefbc2af3cbfee98c281c2",
    "prism_health.py": "05ce42c5c62dcdd932e31f4247860c0bf163315737cfd09e2d4df919189ff8a9",
}
ARCH = {"x86_64": "AMD64", "aarch64": "ARM64"}
ACTIONS = {
    "runtime": "升级运行时",
    "inspect": "版本检查",
    "update": "升级组件",
    "rollback": "回滚组件",
    "secure": "收紧文件权限",
    "live": "在线验收",
    "gateway": "网关验收",
    "prism-runsc": "gVisor 演练",
    "runc": "容器演练",
}
SCRIPTS = Path("scripts")
STORE = Path(".runtime/fleet")
STATE = STORE / "state.json"
LOG = STORE / "events.json"
PIN = "20261226.0"
BINARY = {
    "x86_64": "06e29aac4d74d9f23d68b3c1c23a760e62b78446908b8d8ef3620130a026eeb4",
    "aarch64": "d4c2188ac28dc6d4848bc7e4726aadf830dd7b8f3b75d9b467d02de4b58a7deb",
}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def files(standard):
    return COMMON + (STANDARD if standard else ())


def read(path):
    if (
        path.is_symlink()
        or path.exists()
        and (not path.is_file() or path.stat().st_uid != os.getuid())
    ):
        raise ValueError("unsafe file")
    return path.read_bytes() if path.exists() else None


def replace(path, data, mode=0o600):
    if data is None:
        path.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def encode(data):
    return base64.b64encode(data).decode() if data is not None else None


def bundle(standard):
    folder = Path(__file__).resolve().parent
    result = {}
    for name in files(standard):
        p = folder / {
            "prism_model.py": "prism_cloud/model.py",
            "prism_base.Dockerfile": "prism_cloud/Dockerfile",
        }.get(name, name)
        if p.resolve() != p or not p.is_file():
            raise ValueError("组件包不完整")
        result[name] = encode(p.read_bytes())
    return result


def hashes(data):
    return {k: digest(v) if v is not None else None for k, v in data.items()}


def version(mapping):
    return digest(json.dumps(mapping, sort_keys=True).encode())[:12]


def verify(standard):
    # Run from a fresh interpreter so that the new modules are imported.
    code = """import sys
sys.path.insert(0,'scripts')
import airlock_server,studio_terminal,prism_sessions
from pathlib import Path
if Path("scripts/prism_fleet.py").exists(): import prism_health,prism_fleet
from fclaude import _airlock_api_request as api
s=api('GET','/api/status')
if (s.get('profile')=='prism-standard') != (sys.argv[1]=='cloud') or not s['sandbox_running'] or s['sandbox_paused']:
 raise RuntimeError()
if not isinstance(api('GET','/api/sessions')['items'],list): raise RuntimeError()
"""
    subprocess.run(
        [sys.executable, "-B", "-c", code, "cloud" if standard else "gateway"],
        check=True,
        capture_output=True,
        timeout=35,
    )


def release(standard, action, package):
    names = files(standard)
    state = json.loads(read(STATE) or b"{}")
    before = {n: read(SCRIPTS / n) for n in names}
    modes = {
        n: stat.S_IMODE((SCRIPTS / n).stat().st_mode) & 0o777
        if before[n] is not None
        else 0o600
        for n in names
    }
    current = hashes(before)
    # Existing manifests predate the operations module and image recipe.
    if state and action == "update":
        for n in ("prism_ops.py", "prism_base.Dockerfile"):
            if n not in state["current"] and before[n] is None:
                state["current"][n] = None
    if state and state["current"] != current:
        raise ValueError("changed on server")
    if action == "rollback":
        package = state["backup"]
    if set(package) != set(names):
        raise ValueError("bad file set")
    after = {
        n: base64.b64decode(v, validate=True) if v is not None else None
        for n, v in package.items()
    }
    if action == "update":
        for n, data in after.items():
            if not data or (
                not state
                and before[n] is not None
                and before[n] != data
                and current[n] != BASE.get(n)
                and not (
                    n == "studio_terminal.py"
                    and current[n]
                    == "c7534d67fbf700073c30c9ff180a0f754d601666e06cbf28d23e31245fba364f"
                )
            ):
                raise ValueError("unknown component")
    elif hashes(after) != state["previous"]:
        raise ValueError("damaged backup")
    for n, data in after.items():
        if n.endswith(".py") and data is not None:
            compile(data, n, "exec")
    if before == after and state:
        verify(standard)
        return "same"
    changed = []
    try:
        for n in names:
            if before[n] != after[n]:
                if read(SCRIPTS / n) != before[n]:
                    raise ValueError("concurrent edit")
                replace(SCRIPTS / n, after[n], modes[n])
                changed.append(n)
        if any(read(SCRIPTS / n) != after[n] for n in names):
            raise RuntimeError("write verification failed")
        verify(standard)
        new = {"current": hashes(after)}
        if action == "update" and changed:
            new.update(
                previous=current, backup={n: encode(v) for n, v in before.items()}
            )
        replace(STATE, json.dumps(new).encode())
    except BaseException:
        for n in reversed(changed):
            replace(SCRIPTS / n, before[n], modes[n])
        raise
    return action


def credentials(standard, secure=False):
    paths = [Path(".runtime/airlock/token")]
    if standard:
        paths.extend(
            [
                Path(".runtime/upstream"),
                *(
                    Path.home() / ".config/prism" / n
                    for n in ("model.json", "translation.env", "luna.key")
                ),
            ]
        )
    else:
        paths.append(Path(".secrets.env"))
    private = present = 0
    for path in paths:
        if path.resolve() != path.absolute():
            return "unsafe"
        if not path.exists():
            continue
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
        ):
            return "unsafe"
        present += 1
        if secure and info.st_mode & 0o077:
            with path.open("rb") as f:
                if not os.path.samestat(os.fstat(f.fileno()), info):
                    raise ValueError()
                os.fchmod(f.fileno(), info.st_mode & 0o600)
                info = os.fstat(f.fileno())
        private += not bool(info.st_mode & 0o077)
    return (
        "unsafe"
        if private != present
        else ("private" if present == len(paths) else "partial")
    )


def runtime_info(runtime, arch):
    if runtime == "runsc-stealth":
        return "protected"
    if runtime != "prism-runsc":
        return "external"
    cfg = json.loads(
        subprocess.check_output(
            ["docker", "info", "--format", "{{json .Runtimes}}"], timeout=10
        )
    )
    path = Path("/usr/local/lib/prism-gvisor-" + PIN + "/runsc")
    if cfg[runtime].get("path") != str(path):
        return "different"
    if path.is_symlink() or digest(path.read_bytes()) != BINARY[arch]:
        return "mismatch"
    return "verified"


def audit(action, ok):
    if action not in ACTIONS or type(ok) is not bool:
        raise ValueError()
    if STORE.resolve() != STORE.absolute():
        raise ValueError()
    STORE.mkdir(mode=0o700, exist_ok=True)
    if STORE.stat().st_uid != os.getuid() or STORE.stat().st_mode & 0o077:
        raise ValueError()
    lock = os.open(STORE, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return append_event(action, ok)
    finally:
        os.close(lock)


def append_event(action, ok):
    rows = json.loads(read(LOG) or b"[]")
    rows.append([int(time.time()), action, ok])
    replace(LOG, json.dumps(rows[-100:]).encode())
    return rows[-3:]


def remote(action, standard, package):
    for path in (SCRIPTS, Path(".runtime"), STORE):
        if path.resolve() != path.absolute():
            raise ValueError()
    if (
        standard != Path(".prism-standard-v1").is_file()
        or not (SCRIPTS / "fclaude.py").is_file()
    ):
        raise ValueError()
    STORE.mkdir(mode=0o700, exist_ok=True)
    if STORE.stat().st_uid != os.getuid() or STORE.stat().st_mode & 0o077:
        raise ValueError()
    lock = os.open(Path.home(), os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return locked(action, standard, package)
    finally:
        os.close(lock)


def locked(action, standard, package):
    sys.path.insert(0, "scripts")
    from fclaude import _airlock_api_request as api

    try:
        status = api("GET", "/api/status")
        runtime = status["sandbox_runtime"]
        arch = platform.machine()
        if (
            (status.get("profile") == "prism-standard") != standard
            or arch not in ARCH
            or (not standard and runtime != "runsc-stealth")
        ):
            raise ValueError()
        result = action
        pin = runtime_info(runtime, arch)
        perms = credentials(standard, action == "secure")
        if action == "runtime":
            if (
                not standard
                or runtime != "prism-runsc"
                or pin not in ("different", "verified")
            ):
                raise ValueError()
            if pin == "different":
                # Only the Mac client's fixed installer, never code supplied by the browser.
                subprocess.run(
                    (["sudo", "-n"] if os.getuid() else [])
                    + ["/usr/bin/python3", "-IB", "-", "upgrade"],
                    input=base64.b64decode(package, validate=True),
                    capture_output=True,
                    check=True,
                    timeout=240,
                )
                pin = runtime_info(runtime, arch)
                if pin != "verified":
                    raise RuntimeError()
        if action in ("update", "rollback"):
            result = release(standard, action, package)
        history = json.loads(read(STATE) or b"{}")
        current = hashes({n: read(SCRIPTS / n) for n in files(standard)})
        return {
            "arch": arch,
            "runtime": runtime,
            "pin": pin,
            "permissions": perms,
            "version": version(current),
            "rollback": "backup" in history,
            "result": result,
            "drift": bool(history and current != history["current"]),
            "events": audit(action, True),
        }
    except Exception:
        audit(action, False)
        raise


def operations(data, standard):
    from prism_health import RUNTIMES

    release_id = data["version"]
    if not re.fullmatch("[0-9a-f]{12}", release_id):
        raise ValueError()
    local = version(
        hashes({n: base64.b64decode(v) for n, v in bundle(standard).items()})
    )
    state = (
        "远端文件有变更"
        if data["drift"]
        else ("已同步" if release_id == local else "与本机不同")
    )
    pins = {
        "verified": PIN + " · SHA-256 一致",
        "protected": "独立维护 · 已保护",
        "external": "外部管理",
        "different": "与固定版本不同",
        "mismatch": "校验失败",
    }
    perms = {
        "private": "仅所有者可访问",
        "partial": "部分未配置",
        "unsafe": "权限或文件类型异常",
    }
    rows = [
        {
            "inspect": "版本与审计",
            "update": "已升级 · 新进程加载",
            "same": "版本已一致",
            "secure": "已检查权限",
            "rollback": "已回滚 · 新进程加载",
            "runtime": "已校验注册版本 · 现有容器保持运行",
        }[data["result"]],
        ARCH[data["arch"]] + " · " + RUNTIMES[data["runtime"]],
        "独立网络命名空间 · 仅本地代理套接字" if standard else "内部网络 · 独立网关",
        "Astra · 本机适配器" if standard else "Astra · 原网关适配器",
        "运行时注册  " + pins[data["pin"]],
        "组件  " + release_id + " · " + state,
        "上个版本  " + ("可回滚" if data["rollback"] else "暂无备份"),
        "凭据文件  " + perms[data["permissions"]],
        "近期运维记录 · 本机时间",
    ]
    for ts, action, ok in data["events"][-3:][::-1]:
        if type(ts) is not int or not 0 <= ts < 4102444800 or type(ok) is not bool:
            raise ValueError()
        rows.append(
            time.strftime("%m-%d %H:%M", time.localtime(ts))
            + "  "
            + ACTIONS[action]
            + (" 完成" if ok else " 失败")
        )
    return rows


if __name__ == "__main__":
    op, profile, package = json.load(sys.stdin)
    if (
        op not in ("inspect", "update", "rollback", "secure", "runtime")
        or type(profile) is not bool
    ):
        raise ValueError()
    print(json.dumps(remote(op, profile, package)))
