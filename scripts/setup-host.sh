#!/usr/bin/env bash
set -euo pipefail

# Installs official gVisor (runsc) via Google's official APT repository on Ubuntu
# and registers it in /etc/docker/daemon.json WITHOUT changing the default 'runc' runtime.

export DEBIAN_FRONTEND=noninteractive

echo "[setup-host] Ensuring prerequisites (python3-yaml, gnupg, curl)..."
sudo -E apt-get update -qq
sudo -E apt-get install -y -qq apt-transport-https ca-certificates curl gnupg python3-yaml >/dev/null

if ! command -v runsc >/dev/null 2>&1; then
    echo "[setup-host] Adding official gVisor APT repository..."
    curl -fsSL https://gvisor.dev/archive.key | sudo gpg --batch --yes --dearmor -o /usr/share/keyrings/gvisor-archive-keyring.gpg
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/gvisor-archive-keyring.gpg] https://storage.googleapis.com/gvisor/releases release main" \
        | sudo tee /etc/apt/sources.list.d/gvisor.list >/dev/null
    sudo -E apt-get update -qq
    echo "[setup-host] Installing runsc..."
    sudo -E apt-get install -y -qq runsc
fi

RUNSC_BIN="$(command -v runsc)"
echo "[setup-host] Installed runsc: ${RUNSC_BIN} ($("${RUNSC_BIN}" --version | head -n 1))"

echo "[setup-host] Configuring /etc/docker/daemon.json (preserving default runtime=runc)..."
sudo RUNSC_BIN="${RUNSC_BIN}" python3 - <<'PY'
import json, os

path = "/etc/docker/daemon.json"
cfg = {}
if os.path.exists(path):
    with open(path, "r", encoding="utf-8") as f:
        raw = f.read().strip()
        if raw:
            cfg = json.loads(raw)

runtimes = cfg.setdefault("runtimes", {})
runtimes["runsc"] = {
    "path": os.environ["RUNSC_BIN"],
    "runtimeArgs": [
        "--platform=systrap",
        "--network=sandbox",
    ],
}

with open(path, "w", encoding="utf-8") as f:
    json.dump(cfg, f, indent=2)
    f.write("\n")
print("Updated", path)
PY

echo "[setup-host] Restarting dockerd to load runsc runtime..."
sudo systemctl restart docker
sleep 2

echo "[setup-host] Verifying runsc runtime & existing containers..."
docker info --format 'DefaultRuntime={{.DefaultRuntime}} Runtimes={{.Runtimes}}' | head -c 300
echo ""
docker ps --format 'table {{.Names}}\t{{.Status}}'
echo "[setup-host] Done."
