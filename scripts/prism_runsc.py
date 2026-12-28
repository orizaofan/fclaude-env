"""Register a separate stock gVisor runtime. Invoked only on explicit opt-in."""

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

VERSION = "20261226.0"
DIGESTS = {
    "x86_64": "931dbcbdd7ec8f9d1da8560add77c9ad96aed98e089d8931d7d058e084aaf77cf2e492bdd156b5e809c9eae29fea231fca26947f013f38540f2023f619997e7b",
    "aarch64": "e865fe30caf5ac5cf4d3a132c0202146f571e8f0419551053fc92ab18f40b8d57495de6098c013e1909c54939863ab8fe1a9b2b1f6ca456529f99dceb91781e8",
}
BINARY = {
    "x86_64": "06e29aac4d74d9f23d68b3c1c23a760e62b78446908b8d8ef3620130a026eeb4",
    "aarch64": "d4c2188ac28dc6d4848bc7e4726aadf830dd7b8f3b75d9b467d02de4b58a7deb",
}


ROOT = Path("/usr/local/lib/prism-gvisor-" + VERSION)
CONFIG = Path("/etc/docker/daemon.json")
NAME = "prism-runsc"
SPEC = {"path": str(ROOT / "runsc"), "runtimeArgs": ["--host-uds=open"]}


def managed(spec):
    if (
        not isinstance(spec, dict)
        or set(spec) != {"path", "runtimeArgs"}
        or spec["runtimeArgs"] != SPEC["runtimeArgs"]
    ):
        return False
    return bool(
        re.fullmatch(
            r"/usr/local/lib/prism-gvisor-[0-9]{8}\.[0-9]+/runsc", spec["path"]
        )
    )


def merge(original, *, upgrade=False):
    cfg = json.loads(original if original is not None else b"{}")
    runtimes = cfg.setdefault("runtimes", {})
    if (
        NAME in runtimes
        and runtimes[NAME] != SPEC
        and not (upgrade and managed(runtimes[NAME]))
    ):
        raise ValueError("runtime name conflict")
    runtimes[NAME] = SPEC
    return (json.dumps(cfg, indent=2) + "\n").encode()


def download():
    arch = platform.machine()
    with tempfile.TemporaryDirectory(dir=ROOT.parent) as folder:
        dest = Path(folder) / "files"
        digest = hashlib.sha512()
        url = f"https://storage.googleapis.com/gvisor/releases/release/{VERSION}/{arch}/gvisor.tar.bz2"
        with tempfile.TemporaryFile() as f:
            with urllib.request.urlopen(url, timeout=90) as response:
                for block in iter(lambda: response.read(1 << 20), b""):
                    digest.update(block)
                    f.write(block)
            if digest.hexdigest() != DIGESTS[arch]:
                raise ValueError("gVisor checksum mismatch")
            f.seek(0)
            with tarfile.open(fileobj=f, mode="r:bz2") as archive:
                for entry in archive:
                    path = Path(entry.name)
                    if path.is_absolute() or ".." in path.parts or not entry.isfile():
                        continue
                    if path != Path("runsc") and path.parent != Path("gvisor-bin"):
                        continue
                    target = dest / path
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with archive.extractfile(entry) as source, target.open("xb") as out:
                        shutil.copyfileobj(source, out)
                    target.chmod(0o755)
        dest.chmod(0o755)
        (dest / "gvisor-bin").chmod(0o755)
        subprocess.run([dest / "runsc", "--version"], check=True)
        dest.rename(ROOT)


def install(*, upgrade=False):
    if os.getuid() or CONFIG.is_symlink() or ROOT.is_symlink():
        raise ValueError("requires root and regular paths")
    os.umask(0o022)
    CONFIG.parent.mkdir(exist_ok=True)
    old = CONFIG.read_bytes() if CONFIG.exists() else None
    data = merge(old, upgrade=upgrade)
    previous = json.loads(old or b"{}").get("runtimes", {}).get(NAME)
    if upgrade and (
        not managed(previous) or json.loads(old).get("default-runtime") == NAME
    ):
        raise ValueError("not a separately managed runtime")
    if not ROOT.exists():
        download()

    if ROOT.stat().st_uid or ROOT.stat().st_mode & 0o022:
        raise ValueError("unsafe installation")
    binary = ROOT / "runsc"
    if binary.is_symlink() or binary.stat().st_uid or binary.stat().st_mode & 0o022:
        raise ValueError("unsafe executable")
    if (
        upgrade
        and hashlib.sha256(binary.read_bytes()).hexdigest()
        != BINARY[platform.machine()]
    ):
        raise ValueError("unexpected runtime")

    def registered():
        return (
            json.loads(
                subprocess.check_output(
                    ["docker", "info", "--format", "{{json .Runtimes}}"], timeout=10
                )
            )
            .get(NAME, {})
            .get("path")
        )

    active = registered()
    if active:
        if not previous or active != previous["path"]:
            raise ValueError("runtime already registered externally")
        if active == SPEC["path"]:
            return
    if upgrade and not active:
        raise ValueError("missing runtime")
    mode = CONFIG.stat().st_mode & 0o777 if old is not None else 0o600

    def replace(content, expected):
        with tempfile.TemporaryDirectory(dir=CONFIG.parent) as tmp:
            file = Path(tmp) / "daemon.json"
            if content is not None:
                file.write_bytes(content)
                file.chmod(mode)
                # Docker 20.x lacks --validate. Only the parsed runtimes map is
                # changed and registration is verified after a non-disruptive reload.
                if b"--validate" in subprocess.check_output(["dockerd", "--help"]):
                    subprocess.run(
                        ["dockerd", "--validate", "--config-file", file], check=True
                    )
            if (CONFIG.read_bytes() if CONFIG.exists() else None) != expected:
                raise RuntimeError("concurrent Docker configuration change")
            if content is None:
                CONFIG.unlink()
            else:
                file.replace(CONFIG)

    replace(data, old)
    try:
        subprocess.run(["systemctl", "reload", "docker"], check=True)
        for _ in range(20):
            if registered() == SPEC["path"]:
                return
            time.sleep(0.5)
        raise RuntimeError("Docker did not register gVisor")
    except BaseException:
        replace(old, data)
        subprocess.run(["systemctl", "reload", "docker"], check=True)
        raise


if __name__ == "__main__":
    install(upgrade=sys.argv[1:] == ["upgrade"])
