#!/bin/bash
# Run inside the Linux VM or server, from ~/fclaude.
set -euo pipefail
umask 077
export PATH=$PWD/bin:$PATH
root=$PWD/.runtime/prism-audit
old=fclaude-sandbox
gateway=fclaude-gateway
admin() { if [[ $EUID == 0 ]]; then "$@"; else sudo -n -- "$@"; fi; }
test -f .prism-standard-v1
test -S .runtime/net/model.sock
test -S .runtime/net/proxy.sock
test ! -e "$root"
test "$(docker inspect -f '{{.HostConfig.Runtime}}' "$old")" = prism-runsc
mkdir "$root"
admin install -d -m 0700 -o 1101 -g 1101 "$root/state"
admin install -d -m 0711 -o 1101 -g 1101 "$root/front"
sha256sum .runtime/upstream .runtime/home/.claude/settings.json ~/.config/prism/{model.json,luna.key,translation.env} > "$root/checksums"
tar -czf "$root/backup.tgz" -C "$HOME" fclaude/.runtime/home fclaude/.runtime/workspace fclaude/.runtime/upstream .config/prism
docker inspect -f '{{.Id}}' "$old" > "$root/old.id"
docker run -d --name "$gateway" --network none --init --cap-drop ALL --security-opt no-new-privileges \
  --read-only --tmpfs /tmp:rw,nosuid,nodev,noexec,size=32m --memory 512m --pids-limit 128 --cpus 0.7 \
  --log-opt max-size=1m --log-opt max-file=2 \
  -v "$root/state:/state" -v "$root/front:/front" -v "$PWD/.runtime/net:/back:ro" \
  prism-adapted:Gateway > "$root/gateway.id"
for i in {1..30}; do
  if docker exec "$gateway" test -s /state/mitmproxy-ca-cert.pem; then break; fi
  sleep 1
done
docker exec "$gateway" cat /state/mitmproxy-ca-cert.pem > "$root/ca.pem"
openssl x509 -in "$root/ca.pem" -noout -checkend 86400
docker run --rm --network none prism-adapted:Sandbox cat /etc/ssl/certs/ca-certificates.crt > "$root/roots.pem"
cat "$root/ca.pem" >> "$root/roots.pem"
chmod 444 "$root/roots.pem" "$root/ca.pem"
mkdir "$root/home" "$root/workspace"
admin install -d -m 0700 -o 1000 -g 1000 "$root/home/.claude"
admin chown 1000:1000 "$root/home" "$root/workspace"
