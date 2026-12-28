set -euo pipefail
export PATH=$PWD/bin:$PATH
root=$PWD/.runtime/prism-audit
test "$(docker inspect -f '{{.Id}}' fclaude-sandbox)" = "$(cat "$root/old.id")"
g=$(cat "$root/gateway.id")
c=$(cat "$root/prism-audit-trial.id")
trap 'docker start "$g" >/dev/null' EXIT
docker stop -t 3 "$g" >/dev/null
test "$(docker exec "$c" python3 -IB /opt/prism_wire.py check)" = blocked
docker exec -i "$c" python3 -IB - <<'PY'
import socket
for host in ['192.0.2.1','2001:db8::1','127.0.0.1']:
 for _ in range(10):
  try:
   with socket.create_connection((host,17891 if host=='127.0.0.1' else 443),timeout=1) as s:
    s.sendall(b'CONNECT api.anthropic.com:443 HTTP/1.1\r\nHost: api.anthropic.com:443\r\n\r\n')
    if s.recv(100):raise RuntimeError("unexpected network reply")
  except OSError:pass
print("30/30 blocked, gateway down")
PY
docker start "$g" >/dev/null
trap - EXIT
for i in {1..12}; do
  sleep 1
  if [[ $(docker exec "$c" python3 -IB /opt/prism_wire.py check) = passed ]]; then echo "recovered"; exit 0; fi
done
exit 1
