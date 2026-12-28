#!/bin/bash
set -euo pipefail
umask 077
export PATH=$PWD/bin:$PATH
root=$PWD/.runtime/prism-audit
old=$(cat "$root/old.id")
g=$(cat "$root/gateway.id")
test "$(docker inspect -f '{{.Id}}' fclaude-sandbox)" = "$old"
test "$(docker inspect -f '{{.Id}}' fclaude-gateway)" = "$g"
test "$(docker exec prism-audit-trial python3 -IB /opt/prism_wire.py check)" = passed
tar -tzf "$root/backup.tgz" >/dev/null
sha256sum -c --quiet "$root/checksums"
docker exec -i "$g" python3 - <<'PY'
import json
rows=list(map(json.loads,open("/state/audit.jsonl")))
assert any(x.get("kind")=="result" and x.get("status")==200 and x.get("parsed") for x in rows)
assert any(x.get("kind")=="policy_block" and x.get("reason")=="unapproved_body" for x in rows)
PY
docker rm -f "$(cat "$root/prism-audit-trial.id")" >/dev/null
trap 'bash "$root/rollback.sh"' ERR
docker update --restart=unless-stopped "$g" >/dev/null
docker stop -t 20 "$old" >/dev/null
docker update --restart=no "$old" >/dev/null
docker rename "$old" prism-pre-audit
bash "$root/sandbox.sh" live
python3 -B - <<'PY'
import sys,time
sys.path.insert(0,"scripts")
from fclaude import _airlock_api_request as api
for _ in range(12):
    try:
        if api("POST","/api/network",{})["network"]=="passed":
            break
    except Exception: pass
    time.sleep(2)
else:raise SystemExit(1)
print("Proxy passed")
PY
sha256sum -c --quiet "$root/checksums"
python3 -B scripts/fclaude.py verify
trap - ERR
echo "Activated"
