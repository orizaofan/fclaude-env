#!/usr/bin/env bash
# Fetch and SHA-256 verify the latest CI-built runsc-stealth bundle from the
# orphan `runsc-stealth-dist` branch into ./dist (works on macOS and Linux).
set -euo pipefail

DEST_DIR="${1:-dist}"
REPO_URL="${2:-$(git remote get-url origin)}"

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT

echo "[fetch-stealth] Fetching orphan branch 'runsc-stealth-dist' from ${REPO_URL}..."
git clone --depth 1 --branch runsc-stealth-dist "${REPO_URL}" "${TMP_DIR}/repo"

python3 - "${TMP_DIR}/repo" "${DEST_DIR}" <<'PY'
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys

repo = Path(sys.argv[1])
dest = Path(sys.argv[2])

archive = repo / "runsc-stealth-linux-amd64.tar.xz"
archive_sha_file = repo / "runsc-stealth-linux-amd64.tar.xz.sha256"
build_info = repo / "BUILD_INFO.json"

expected_archive_sha = archive_sha_file.read_text(encoding="utf-8").split()[0]
actual_archive_sha = hashlib.sha256(archive.read_bytes()).hexdigest()
if actual_archive_sha != expected_archive_sha:
    raise RuntimeError(f"Archive SHA256 mismatch: {actual_archive_sha} != {expected_archive_sha}")

stage = repo / "_extracted"
stage.mkdir()
subprocess.run(["tar", "-C", str(stage), "-xJf", str(archive)], check=True)

for manifest_name in ("runsc-stealth-linux-amd64.sha256", "gvisor-bin.sha256"):
    for line in (stage / manifest_name).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        digest, rel = line.split()
        target = stage / rel
        got = hashlib.sha256(target.read_bytes()).hexdigest()
        if got != digest:
            raise RuntimeError(f"Inner SHA256 mismatch for {rel}: {got} != {digest}")
        target.chmod(0o755)

if dest.exists():
    shutil.rmtree(dest)
dest.parent.mkdir(parents=True, exist_ok=True)
shutil.move(str(stage), str(dest))
if build_info.exists():
    shutil.copy2(build_info, dest / "BUILD_INFO.json")
    print("[fetch-stealth] Verified BUILD_INFO:", json.dumps(json.loads(build_info.read_text()), indent=2))
print(f"[fetch-stealth] Extracted and verified bundle in {dest}")
PY
