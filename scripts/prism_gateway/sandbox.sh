#!/bin/bash
set -euo pipefail
export PATH=$PWD/bin:$PATH
root=$PWD/.runtime/prism-audit
test -s "$root/ca.pem"
test -s "$root/roots.pem"
test -S "$root/front/model.sock"
test -S "$root/front/proxy.sock"
restart=no
name=prism-audit-trial
data=$root
settings=(-v "$PWD/.runtime/home/.claude/settings.json:/home/node/.claude/settings.json:ro")
if [[ ${1:-trial} == live ]]; then
    settings=()
    restart=unless-stopped
    name=fclaude-sandbox
    data=$PWD/.runtime
fi
docker run -d --restart="$restart" --name "$name" --runtime prism-runsc --init --network none \
  --cap-drop ALL --security-opt no-new-privileges --memory 2g --cpus 1 --pids-limit 512 \
  --label prism.audit=1 --env HTTP_PROXY=http://127.0.0.1:17891 --env HTTPS_PROXY=http://127.0.0.1:17891 \
  --env http_proxy=http://127.0.0.1:17891 --env https_proxy=http://127.0.0.1:17891 \
  --env NO_PROXY=localhost,127.0.0.1 --env no_proxy=localhost,127.0.0.1 \
  --env SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt --env NODE_EXTRA_CA_CERTS=/opt/prism-ca.pem \
  --env REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt \
  -v "$root/front:/run/prism:ro" -v "$root/ca.pem:/opt/prism-ca.pem:ro" \
  -v "$root/roots.pem:/etc/ssl/certs/ca-certificates.crt:ro" \
  -v "$PWD/scripts/prism_wire.py:/opt/prism_wire.py:ro" \
  -v "$data/home:/home/node" -v "$data/workspace:/workspace" \
  "${settings[@]}" prism-adapted:Sandbox /usr/bin/python3 -IB /opt/prism_wire.py serve > "$root/$name.id"
sleep 2
docker exec "$name" sh -c 'id -un; locale charmap; date +%Z%z; head -1 /etc/os-release; claude --version; python3 -IB /opt/prism_wire.py isolation; python3 -IB /opt/prism_wire.py check'
