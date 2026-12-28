"""Host-side Prism operations. The manager receives status codes and encrypted snapshots."""

import concurrent.futures
import fcntl
import hashlib
import json
import os
import platform
import re
import socket
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path

import prism_fleet as fleet
import prism_health as health

HOME = Path.home()
STORE = fleet.STORE
CONF = HOME / ".config/prism"
TRANSIT = CONF / "transit"
BASE = Path("scripts/prism_base.Dockerfile")
BOX = health.CONTAINER
MIB = 1024**2
PROFILE = STORE / "limits.json"
REGION = """
import urllib.request, sys, ipaddress, json
handler=urllib.request.ProxyHandler({} if sys.argv[1]=="gateway" else {"https":"http://127.0.0.1:17891"})
class NoRedirect(urllib.request.HTTPRedirectHandler):
 def redirect_request(self,*args):return None
opener=urllib.request.build_opener(handler,NoRedirect())
try:
 with opener.open("https://www.cloudflare.com/cdn-cgi/trace",timeout=9) as r:
  data=dict(x.split("=",1) for x in r.read(4096).decode().splitlines() if "=" in x)
  print(json.dumps([data["loc"],str(ipaddress.ip_address(data["ip"]))]))
except (OSError, ValueError, KeyError):
 with opener.open("https://ipinfo.io/country",timeout=8) as r:
  print(json.dumps([r.read(16).decode().strip(),""]))
"""
TOOLS = """set -eu
. /etc/os-release
echo "$ID $VERSION_ID"
node --version
tmux -V
claude --version
python3 --version
git --version
"""
SMOKE = (
    TOOLS
    + """
test "$(id -u)" -ne 0
for cmd in curl jq rg gcc; do command -v "$cmd" >/dev/null; done
python3 -c 'import scipy,numpy,sympy'
tmux -L prism-check new-session -d -s isolated 'sleep 4'
tmux -L prism-check has-session -t isolated
"""
)


class Refused(Exception):
    pass


def run(*args, timeout=22, data=None):
    return (
        subprocess.run(
            args, check=True, timeout=timeout, input=data, capture_output=True
        )
        .stdout.decode()
        .strip()
    )


def docker(*args, **kw):
    return run("docker", *args, **kw)


def inspect(name=BOX):
    return json.loads(docker("inspect", "-f", "{{json .HostConfig}}", name))


def limits(cfg):
    return [cfg["NanoCpus"] / 1e9, cfg["Memory"] // MIB, cfg["PidsLimit"] or 0]


def validate(values):
    if not isinstance(values, list) or len(values) != 3:
        raise Refused("limits")
    cpu, mem, pids = values
    if (
        type(cpu) not in (int, float)
        or not 0.25 <= cpu <= 32
        or not float(cpu * 4).is_integer()
        or type(mem) != int
        or not 512 <= mem <= 131072
        or type(pids) != int
        or not 64 <= pids <= 32768
    ):
        raise Refused("limits")
    return values


def quota_args(values):
    cpu, mem, pids = validate(values)
    return ["--cpus", str(cpu), "--memory", str(mem) + "m", "--pids-limit", str(pids)]


def base_tag():
    return "prism-tools:" + fleet.digest(BASE.read_bytes())[:12]


def tool_versions(output):
    lines = output.splitlines()
    if len(lines) != 6 or not re.fullmatch(r"(ubuntu|debian) [0-9.]+", lines[0]):
        raise ValueError()
    return [lines[0]] + [
        re.search(r"[0-9]+(?:\.[0-9]+){1,3}[a-z]?", s)[0] for s in lines[1:]
    ]


def trial(values, kind, build=False):
    args = quota_args(values)
    tag = base_tag()
    if build:
        uid = os.getuid() or 1000
        docker(
            "build",
            "--build-arg",
            "PRISM_UID=" + str(uid),
            "-t",
            tag,
            "-",
            data=BASE.read_bytes(),
            timeout=1200,
        )
    runtime = "runsc" if kind == "gateway" else inspect()["Runtime"]
    if runtime not in ("prism-runsc", "runc", "runsc"):
        raise Refused("image")
    name = "prism-verify-" + os.urandom(8).hex()
    try:
        got = tool_versions(
            docker(
                "run",
                "--rm",
                "--name",
                name,
                "--runtime",
                runtime,
                "--network",
                "none",
                "--cap-drop",
                "ALL",
                "--security-opt",
                "no-new-privileges",
                *args,
                tag,
                "sh",
                "-c",
                SMOKE,
                timeout=70,
            )
        )
        if got[:4] != ["ubuntu 24.04", "22.24.0", "3.4", "2.1.358"]:
            raise Refused("image")
        return got
    except subprocess.TimeoutExpired:
        docker("rm", "-f", name)
        raise


def resources(cfg):
    raw = json.loads(docker("stats", "--no-stream", "--format", "{{json .}}", BOX))

    def size(s):
        m = re.fullmatch(r"([0-9.]+)([KMGT]?i?B)", s.strip())
        return round(
            float(m[1]) * 1024 ** (["B", "KiB", "MiB", "GiB", "TiB"].index(m[2]) - 2)
        )

    return {
        "limits": limits(cfg),
        "usage": [
            float(raw["CPUPerc"].rstrip("%")),
            size(raw["MemUsage"].split("/")[0]),
            int(raw["PIDs"]),
        ],
        "plan": json.loads(fleet.read(PROFILE) or b"null"),
    }


def set_limits(values, kind, apply, save=True):
    validate(values)
    if (
        values[0] > (os.cpu_count() or 1)
        or values[1]
        > (os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // MIB) - 512
    ):
        raise Refused("limits")
    trial(values, kind)
    if apply:
        before = limits(inspect())
        if before != values:
            usage = resources(inspect())["usage"]
            if values[1] < usage[1] + 256 or values[2] < usage[2] + 32:
                raise Refused("limits")
            if busy():
                raise Refused("busy")
            validate(before)
            try:
                docker("update", *quota_args(values), BOX)
                if limits(inspect()) != values:
                    raise Refused("limits")
            except Exception:
                docker("update", *quota_args(before), BOX)
                raise
    if save:
        fleet.replace(PROFILE, json.dumps(values).encode())


def busy():
    from fclaude import _airlock_api_request as api

    s = api("GET", "/api/status")
    return bool(
        s.get("queue_depth")
        or s.get("translating_now")
        or any(
            row.get("status") in ("running", "busy")
            for row in api("GET", "/api/sessions")["items"]
        )
    )


def loopback(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


def mac_chain():
    from prism_network import parse, read_config

    cfg = json.loads(fleet.read(TRANSIT / "client.json"))
    proxy, relay = cfg["outbounds"]
    local = parse(read_config())
    if not local:
        raise Refused("chain")
    u, user, password = local
    (inbound,) = cfg["inbounds"]
    (account,) = inbound["settings"]["accounts"]
    if not (
        u.scheme == "socks5h"
        and u.hostname == inbound["listen"] == "127.0.0.1"
        and u.port == inbound["port"] == 35482
        and user.decode() == account["user"]
        and password.decode() == account["pass"]
        and inbound["settings"]["auth"] == "password"
        and not inbound["settings"].get("udp")
        and proxy["tag"] == "proxy"
        and proxy["protocol"] == "shadowsocks"
        and proxy["streamSettings"]["sockopt"]["dialerProxy"]
        == relay["tag"]
        == "transit"
        and relay["protocol"] == "vless"
        and relay["settings"]["address"] == "127.0.0.1"
        and relay["settings"]["port"] == 35481
        and not cfg.get("routing")
    ):
        raise Refused("chain")
    return cfg


def chain_edit(params, apply):
    from prism_xray import BINARY, outbound

    cfg = mac_chain()
    old = fleet.read(TRANSIT / "client.json")
    for key, scheme in [("entry", "vless://"), ("exit", "ss://")]:
        val = params.get(key, "")
        if not val:
            continue
        if (
            not isinstance(val, str)
            or len(val) > 4096
            or not val.startswith(scheme)
            or re.search(r"[\s\\]", val)
        ):
            raise Refused("chain")
        item = outbound(val)
        if key == "entry":
            # The SSH target is pinned by the Mac launcher, never taken from a web request.
            item["settings"].update(address="127.0.0.1", port=35481)
            item["tag"] = "transit"
            cfg["outbounds"][1] = item
        else:
            item["tag"] = "proxy"
            item["streamSettings"] = {"sockopt": {"dialerProxy": "transit"}}
            cfg["outbounds"][0] = item
    run(BINARY, "run", "-test", "-c", "stdin:", data=json.dumps(cfg).encode())
    if not apply or json.loads(old) == cfg:
        return "validated"
    if busy():
        raise Refused("busy")
    from fclaude import _airlock_api_request as api

    path = TRANSIT / "client.json"
    if fleet.read(path) != old or not loopback(35481):
        raise Refused("chain")

    def restart():
        run("sudo", "-n", "systemctl", "restart", "prism-transit.service")
        for _ in range(18):
            if loopback(35482):
                break
            time.sleep(0.5)
        return api("POST", "/api/network", {})["network"] == "passed"

    try:
        fleet.replace(path, json.dumps(cfg).encode())
        if not restart() or route("mac")["region"] != "TW":
            raise Refused("chain")
    except Exception:
        fleet.replace(path, old)
        restart()
        raise
    return "saved"


def route(kind):
    from fclaude import _airlock_api_request as api

    result = {
        "state": "isolation",
        "region": "",
        "latency": 0,
        "relay": False,
        "local": False,
        "epoch": 0,
    }
    try:
        gateway = kind == "gateway"
        if not (health.gateway_isolation() if gateway else health.isolation()):
            return result
        if kind == "mac":
            result["state"] = "chain"
            mac_chain()
            result["relay"] = loopback(35481)
            result["local"] = loopback(35482)
            if not result["relay"] or not result["local"]:
                return result
        result["state"] = "blocked"
        if gateway:
            docker("exec", "fclaude-gateway", "test", "-f", "/run/fclaude/ready")
        elif api("GET", "/api/status").get("network") != "passed":
            return result
        result["state"] = "probe"
        start = time.monotonic()
        region, ip = json.loads(
            docker(
                "exec",
                BOX,
                "/usr/local/bin/enter-dev",
                "python3",
                "-IB",
                "-c",
                REGION,
                kind,
                timeout=22,
            )
        )
        if not re.fullmatch("[A-Z]{2}", region):
            raise ValueError()
        result.update(
            region=region, latency=round((time.monotonic() - start) * 1000), state="up"
        )
        # Only a sequence number leaves this server. No raw addresses in files or logs.
        with (STORE / "exit.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            p = STORE / "exit.json"
            prev = json.loads(fleet.read(p) or b"{}")
            salt = prev.get("salt") or os.urandom(32).hex()
            code = (
                hashlib.sha256((salt + ip).encode()).hexdigest()
                if ip
                else prev.get("digest")
            )
            epoch = prev.get("epoch", 0) + int(code != prev.get("digest"))
            if code != prev.get("digest"):
                fleet.replace(
                    p,
                    json.dumps({"salt": salt, "digest": code, "epoch": epoch}).encode(),
                )
            result["epoch"] = epoch
    except health.ERRORS:
        return result
    return result


def snapshot_paths(kind):
    paths = [Path("scripts") / n for n in fleet.files(kind != "gateway")]
    paths.extend([Path("scripts/fclaude.py"), PROFILE, fleet.STATE])
    if kind == "gateway":
        paths.extend(
            [
                Path(".secrets.env"),
                *Path(".runtime/gateway-secrets").glob("*.secret"),
                *Path(".runtime/gateway-addons").glob("*.py"),
                *Path("profiles").glob("*.yaml"),
            ]
        )
    else:
        paths.extend(
            [
                Path(".runtime/upstream"),
                Path("image/Dockerfile"),
                *(CONF / n for n in ("model.json", "translation.env", "luna.key")),
                *(
                    Path("scripts") / n
                    for n in ("prism_wire.py", "prism_xray.py", "vless_to_xray.py")
                ),
            ]
        )
        if kind == "mac":
            paths.extend(
                TRANSIT / n
                for n in ("previous", "unit", "unit-v2", "client.json", "supervise.py")
            )
    return {
        str(p.relative_to(HOME) if p.is_absolute() else Path("fclaude") / p): p
        for p in paths
    }


def snapshot_data(kind):
    items = {}
    for n, p in snapshot_paths(kind).items():
        if p.resolve() != p.absolute():
            raise Refused("unsafe")
        data = fleet.read(p)
        if data is not None:
            items[n] = [fleet.encode(data), p.stat().st_mode & 0o777]
    return items


def registration(runtime):
    data = json.loads(docker("info", "--format", "{{json .Runtimes}}"))
    spec = data.get(runtime, {})
    return {
        "name": runtime,
        "path": spec.get("path"),
        "args": spec.get("runtimeArgs", []),
    }


def snapshot(kind, params, op):
    from base64 import b64decode

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = b64decode(params["key"], validate=True)
    context = (
        "prism:1:" + kind + ":" + params["id"] + ":" + platform.machine()
    ).encode()
    if op == "backup":
        cfg = inspect()
        image = docker("inspect", "-f", "{{.Image}}", BOX)
        units = {}
        for name in ("prism-console", "prism-model", "prism-transit"):
            src = Path("/etc/systemd/system") / (name + ".service")
            if src.exists() and not src.is_symlink():
                units[name] = fleet.encode(src.read_bytes())
        obj = {
            "items": snapshot_data(kind),
            "runtime": cfg["Runtime"],
            "registration": registration(cfg["Runtime"]),
            "image": image,
            "limits": limits(cfg),
            "units": units,
            "release": base_tag(),
        }
        nonce = os.urandom(12)
        blob = nonce + AESGCM(key).encrypt(
            nonce, zlib.compress(json.dumps(obj).encode()), context
        )
        return {"blob": fleet.encode(blob), "count": len(obj["items"])}
    blob = b64decode(params["blob"], validate=True)
    data = AESGCM(key).decrypt(blob[:12], blob[12:], context)
    obj = json.loads(data if data.startswith(b"{") else zlib.decompress(data))
    paths = snapshot_paths(kind)
    files = obj["items"]
    if not files or not set(files) <= paths.keys():
        raise Refused("unsafe")
    diff = {}
    with tempfile.TemporaryDirectory(dir=STORE) as tmp:
        for i, (n, (data, mode)) in enumerate(files.items()):
            path = paths[n]
            if path.resolve() != path.absolute() or mode & ~0o777:
                raise Refused("unsafe")
            dest = Path(tmp) / str(i)
            content = b64decode(data, validate=True)
            fleet.replace(dest, content)
            if fleet.read(dest) != content:
                raise Refused("unsafe")
            old = fleet.read(path)
            if old != content:
                diff[path] = (content, mode, old)
        same_runtime = inspect()["Runtime"] == obj["runtime"]
        if same_runtime and "registration" in obj:
            same_runtime = registration(obj["runtime"]) == obj["registration"]
        same_image = docker("inspect", "-f", "{{.Image}}", BOX) == obj["image"]
        same_units = all(
            (Path("/etc/systemd/system") / (n + ".service")).read_bytes()
            == b64decode(v, validate=True)
            for n, v in obj["units"].items()
        )
        if op == "restore" and not (same_runtime and same_image and same_units):
            raise Refused("drift")
        if op == "restore" and (diff or limits(inspect()) != obj["limits"]):
            if busy():
                raise Refused("busy")
            done = []
            try:
                for path, (content, mode, old) in diff.items():
                    if fleet.read(path) != old:
                        raise Refused("drift")
                    done.append(
                        (
                            path,
                            old,
                            path.stat().st_mode & 511 if old is not None else mode,
                        )
                    )
                    fleet.replace(path, content, mode)
                if kind == "mac":
                    mac_chain()
                fleet.verify(kind != "gateway")
                if limits(inspect()) != obj["limits"]:
                    set_limits(obj["limits"], kind, True, save=False)
            except BaseException:
                for p, old, m in reversed(done):
                    fleet.replace(p, old, m)
                raise
    return {
        "count": len(files),
        "different": len(diff),
        "runtime": same_runtime,
        "image": same_image,
        "units": same_units,
        "limits": limits(inspect()) == obj["limits"],
    }


def report(kind, quick):
    if quick:
        return route(kind)
    cfg = inspect()
    # Sample before starting the CLI or egress probe inside the container.
    stats = resources(cfg)
    with concurrent.futures.ThreadPoolExecutor(1) as pool:
        path = pool.submit(route, kind)
        tools = tool_versions(
            docker("exec", BOX, "/usr/local/bin/enter-dev", "sh", "-c", TOOLS)
        )
        try:
            candidate = docker("image", "inspect", "-f", "{{.Id}}", base_tag())
            base = (
                "active"
                if candidate == docker("inspect", "-f", "{{.Image}}", BOX)
                else "staged"
            )
        except subprocess.SubprocessError:
            base = "missing"
        return {
            "path": path.result(),
            "resources": stats,
            "base": base,
            "tools": tools,
            "runtime": cfg["Runtime"],
            "arch": platform.machine(),
        }


def execute(kind, op, params):
    if (
        kind not in ("mac", "gateway", "cloud")
        or (kind == "gateway") == Path(".prism-standard-v1").is_file()
    ):
        raise Refused("profile")
    if (kind == "mac") != TRANSIT.is_dir():
        raise Refused("profile")
    if STORE.resolve() != STORE.absolute():
        raise Refused("unsafe")
    STORE.mkdir(exist_ok=True, mode=0o700)
    if STORE.stat().st_mode & 0o077:
        raise Refused("unsafe")
    if op in ("overview", "poll"):
        return report(kind, op == "poll")
    lock = os.open(HOME, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if op in ("backup", "verify", "restore"):
            return snapshot(kind, params, op)
        if op in ("chain", "validate") and kind == "mac":
            return {"result": chain_edit(params, op == "chain")}
        if op in ("plan", "apply"):
            set_limits(params["values"], kind, op == "apply")
            return {"values": params["values"]}
        if op in ("build", "trial"):
            return {
                "tools": trial(
                    params.get("values") or limits(inspect()), kind, op == "build"
                )
            }
        raise Refused("request")
    finally:
        os.close(lock)


if __name__ == "__main__":
    os.umask(0o077)
    os.environ["PATH"] = str(Path.cwd() / "bin") + ":/usr/local/bin:/usr/bin:/bin"
    try:
        request = json.loads(sys.stdin.buffer.read(32 << 20))
        print(json.dumps(execute(*request)))
    except Refused as exc:
        print(json.dumps({"error": str(exc)}))
    except Exception:  # noqa: BLE001 - never return provider diagnostics or credentials
        print('{"error":"failed"}')
