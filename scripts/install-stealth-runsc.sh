#!/usr/bin/env bash
# Install a verified CI release alongside the distribution's runsc, without
# touching /usr/bin/gvisor-bin or restarting Docker.
set -euo pipefail

if [[ $# != 1 || ! -f "$1" ]]; then
    echo "Usage: $0 /path/to/dist/runsc-stealth-linux-amd64" >&2
    exit 2
fi
[[ "$(docker info --format '{{.DefaultRuntime}}')" == runc ]]
systemctl show docker --property=CanReload --value | grep -qx yes

sudo python3 - "$1" <<'PY'
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time

src = Path(sys.argv[1]).absolute()
root = Path("/usr/local/lib/fclaude")
binary = root / "runsc-stealth"
path = Path("/etc/docker/daemon.json")
sidecars = {
    "checkpointgofer", "gvisor-proc-umounter", "gvisor-sentry-prewarmer",
    "gvisor_sentry", "runsc-fd-parking", "runsc-metric-server", "runsc-netgofer",
}
expected = {src.name} | {"gvisor-bin/" + name for name in sidecars}
digests = {}
for manifest in (src.name + ".sha256", "gvisor-bin.sha256"):
    for line in (src.parent / manifest).read_text().splitlines():
        digest, name = line.split()
        if name not in expected or name in digests:
            raise ValueError(f"Unexpected checksum entry: {name}")
        digests[name] = digest
if digests.keys() != expected:
    raise ValueError("Missing binary or sidecar checksum")

cfg = json.loads(path.read_text()) if path.exists() else {}
cfg.setdefault("runtimes", {})["runsc-stealth"] = {
    "path": str(binary),
    "runtimeArgs": ["--platform=systrap", "--network=sandbox"],
}
root.mkdir(mode=0o755, parents=True, exist_ok=True)
with tempfile.TemporaryDirectory(dir=path.parent) as tmp, tempfile.TemporaryDirectory(dir=root) as staging:
    candidate = Path(tmp) / "daemon.json"
    candidate.write_text(json.dumps(cfg, indent=2) + "\n")
    if path.exists():
        shutil.copymode(path, candidate)
    subprocess.run(["dockerd", "--validate", "--config-file", str(candidate)], check=True)

    stage = Path(staging)
    (stage / "gvisor-bin").mkdir()
    for name, digest in digests.items():
        source = src.parent / name
        dest = stage / (binary.name if name == src.name else name)
        if source.is_symlink() or not source.is_file():
            raise ValueError(f"Not a regular file: {name}")
        shutil.copyfile(source, dest)
        if hashlib.sha256(dest.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Checksum mismatch: {name}")
        dest.chmod(0o755)
    # Keep both generations on the same filesystem for atomic file replacement.
    changed = []
    try:
        for new, target in [(stage / "gvisor-bin", root / "gvisor-bin"),
                            (stage / binary.name, binary), (candidate, path)]:
            previous = new.with_name("old-" + new.name)
            if target.is_dir():
                os.replace(target, previous)
            elif target.exists():
                shutil.copy2(target, previous)
            changed.append((target, previous))
            os.replace(new, target)
        subprocess.run(["systemctl", "reload", "docker"], check=True)
        for _ in range(30):
            info = json.loads(subprocess.check_output(["docker", "info", "--format", "{{json .}}"], timeout=10))
            runtimes = info["Runtimes"]
            if (info["DefaultRuntime"] == "runc" and "runsc" in runtimes
                    and runtimes.get("runsc-stealth", {}).get("path") == str(binary)):
                break
            time.sleep(0.5)
        else:
            raise RuntimeError("Docker did not register runsc-stealth")
    except BaseException:
        for target, previous in reversed(changed):
            if target.is_dir():
                os.replace(target, stage / "failed-sidecars")
            if previous.exists():
                os.replace(previous, target)
            else:
                target.unlink(missing_ok=True)
        subprocess.run(["systemctl", "reload", "docker"])
        raise
print("Installed and registered", binary)
PY
docker info --format 'DefaultRuntime={{.DefaultRuntime}}'
/usr/local/lib/fclaude/runsc-stealth --version
