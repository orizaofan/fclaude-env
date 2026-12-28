#!/usr/bin/env bash
set -euo pipefail

PROFILE_PATH="${FCLAUDE_PROFILE_PATH:-/etc/fclaude/profile.yaml}"
CA_EXPORT_DIR="${FCLAUDE_CA_EXPORT_DIR:-/shared/ca}"
AUDIT_DIR="${FCLAUDE_AUDIT_DIR:-/var/log/fclaude}"
INTERNAL_SUBNET="${FCLAUDE_INTERNAL_SUBNET:-10.200.10.0/24}"
MITM_CONFDIR="/home/mitm/.mitmproxy"

mkdir -p "${CA_EXPORT_DIR}" "${AUDIT_DIR}" "${MITM_CONFDIR}" /run/fclaude
chown -R mitm:mitm "${MITM_CONFDIR}"
chown -R root:root /run/fclaude
for sec_file in /etc/fclaude/*.secret; do
    if [[ -f "${sec_file}" ]]; then
        chown mitm:mitm "${sec_file}"
        chmod 600 "${sec_file}"
    fi
done
chmod 777 "${AUDIT_DIR}"
touch "${AUDIT_DIR}/audit.jsonl"
chmod 666 "${AUDIT_DIR}/audit.jsonl"

# Install a closed network boundary before name resolution, listeners or preflight.
# Leave Docker's own nftables tables intact. No raw forwarding is required.
rm -f /run/fclaude/ready /run/fclaude/upstream.env /run/fclaude/xray.json
nft -f - <<'LOCK'
table inet fclaude_lock
delete table inet fclaude_lock
table inet fclaude_lock {
    chain forward {
        type filter hook forward priority -10; policy drop;
    }
    chain input {
        type filter hook input priority -10; policy drop;
        iifname "lo" accept
        ct direction reply ct state established,related accept
    }
    chain output {
        type filter hook output priority filter; policy drop;
        ct direction reply ct state established,related accept
        ip daddr 127.0.0.1 accept
        # Only initial resolution of the configured proxy via Docker DNS.
        meta skuid 0 ip daddr 127.0.0.11 accept
    }
}
LOCK

# Identify the internal interface (attached to fclaude-internal subnet)
INT_IF=""
for _ in $(seq 1 20); do
    INT_IF="$(ip -o -4 addr show | awk -v prefix="10.200.10." '$4 ~ "^"prefix {print $2; exit}')"
    [[ -n "${INT_IF}" ]] && break
    sleep 0.2
done
if [[ -z "${INT_IF}" ]]; then
    echo "[gateway] ERROR: Could not find internal interface in 10.200.10.0/24" >&2
    ip -4 addr show >&2
    exit 1
fi
echo "[gateway] Internal interface detected: ${INT_IF}"

# The converter resolves only the configured peer and returns a validated
# numeric IPv4 address and port. Neither the URI nor passwords enter the shell.
ENDPOINT="$(timeout 15 python3 /opt/gateway/vless_to_xray.py /run/fclaude/xray.json)"
read -r PEER_IP PEER_PORT <<<"$ENDPOINT"
unset FCLAUDE_UPSTREAM_URI FCLAUDE_TRANSIT_URI ENDPOINT
chmod 600 /run/fclaude/xray.json
chown xray:xray /run/fclaude/xray.json
nft -f - <<EOF
flush chain inet fclaude_lock output
add rule inet fclaude_lock output ct direction reply ct state established,related accept
add rule inet fclaude_lock output ip daddr 127.0.0.1 accept
add rule inet fclaude_lock output meta skuid 1102 ip daddr ${PEER_IP} tcp dport ${PEER_PORT} counter accept
add rule inet fclaude_lock output counter drop
EOF

wait_listener() {
    local pid="$1" port="$2"
    for _ in $(seq 1 60); do
        kill -0 "$pid" 2>/dev/null || break
        if ss -H -lnt "sport = :${port}" | grep -q .; then return 0; fi
        sleep 0.2
    done
    echo "[gateway] Required listener unavailable. Network remains closed." >&2
    exit 1
}

gosu xray /usr/local/bin/xray run -test -c /run/fclaude/xray.json >/dev/null 2>&1 || {
    echo "[gateway] Invalid proxy configuration. Network remains closed." >&2
    exit 1
}
gosu xray /usr/local/bin/xray run -c /run/fclaude/xray.json >/var/log/fclaude/xray.log 2>&1 &
XRAY_PID=$!
wait_listener "$XRAY_PID" 10808
wait_listener "$XRAY_PID" 12345
timeout 18 python3 /opt/gateway/preflight.py

# 4. Pre-generate mitmproxy CA and export ONLY the public cert for sandbox
if [[ ! -f "${MITM_CONFDIR}/mitmproxy-ca-cert.pem" ]]; then
    echo "[gateway] Generating gateway CA certificate..."
    gosu mitm python3 - <<'PY'
from pathlib import Path
from mitmproxy.certs import CertStore
CertStore.from_store(Path("/home/mitm/.mitmproxy"), "mitmproxy", 2048)
PY
fi

# 5. Start DNS guard as uid=dnsguard (1103) and uTLS mimicry relay as uid=utls (1104)
echo "[gateway] Starting dns_guard..."
gosu dnsguard python3 /opt/gateway/dns_guard.py >/var/log/fclaude/dns_guard.log 2>&1 &
DNS_PID=$!

python3 -c 'import secrets; open("/run/fclaude/utls.token", "w").write(secrets.token_hex(32) + "\n")'
chmod 0444 /run/fclaude/utls.token
UTLS_FP="$(python3 -c 'import yaml; p=yaml.safe_load(open("/etc/fclaude/profile.yaml")) or {}; print((p.get("utls") or {}).get("fingerprint") or "chrome")')"
echo "[gateway] Starting utls-relay on 127.0.0.1:18080 (fingerprint=${UTLS_FP})..."
gosu utls /usr/local/bin/utls-relay \
    -listen 127.0.0.1:18080 \
    -socks 127.0.0.1:10808 \
    -fp "${UTLS_FP}" \
    -token-file /run/fclaude/utls.token >/var/log/fclaude/utls_relay.log 2>&1 &
UTLS_PID=$!

# 6. Apply zero-leak nftables interception rules
# IMPORTANT: Do NOT run `flush ruleset` inside Docker — it would wipe Docker's
# embedded 127.0.0.11 DNS NAT rules (DOCKER_OUTPUT/DOCKER_POSTROUTING).
echo "[gateway] Applying nftables zero-leak transparent MITM rules..."
nft -f - <<EOF
table inet fclaude_filter
delete table inet fclaude_filter
table ip fclaude_nat
delete table ip fclaude_nat

table inet fclaude_filter {
    chain forward {
        type filter hook forward priority 0; policy drop;
        # Sandbox is NEVER allowed raw IP forwarding out of the gateway
        iifname "${INT_IF}" log prefix "[fclaude-drop-fwd] " drop
    }

    chain input {
        type filter hook input priority 0; policy accept;
        ct state established,related accept
        # Drop IPv6 from sandbox
        iifname "${INT_IF}" meta nfproto ipv6 drop
        # Allow DNS (:53 -> redirected to :5353) and MITM (:80/:443 -> redirected to :8080)
        iifname "${INT_IF}" tcp dport { 5353, 8080 } accept
        iifname "${INT_IF}" udp dport 5353 accept
        # Block all other UDP (QUIC 443, STUN, WebRTC) and unexpected ports from sandbox
        iifname "${INT_IF}" meta l4proto udp log prefix "[fclaude-drop-udp] " drop
        iifname "${INT_IF}" meta l4proto tcp ct state new log prefix "[fclaude-drop-tcp] " drop
    }
}

table ip fclaude_nat {
    chain prerouting {
        type nat hook prerouting priority dstnat; policy accept;

        # Redirect ALL sandbox DNS (even hardcoded 8.8.8.8:53) to local dns_guard
        iifname "${INT_IF}" udp dport 53 redirect to :5353
        iifname "${INT_IF}" tcp dport 53 redirect to :5353

        # Never redirect traffic destined to private/metadata IPs into MITM
        iifname "${INT_IF}" ip daddr { 127.0.0.0/8, 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16 } return

        # Transparently intercept HTTP & HTTPS into mitmproxy (:8080)
        iifname "${INT_IF}" tcp dport { 80, 443 } redirect to :8080
    }

    chain output {
        type nat hook output priority -101; policy accept;

        # Force any DNS from mitmproxy (uid=mitm) through local dns_guard as well
        meta skuid 1101 udp dport 53 redirect to :5353
        meta skuid 1101 tcp dport 53 redirect to :5353

        # Route mitmproxy's own outbound TCP (uid=mitm) into xray dokodemo-door (:12345)
        # Xray itself runs as uid=xray so there is zero loop.
        meta skuid 1101 ip daddr { 127.0.0.0/8, 10.200.10.0/24 } return
        meta skuid 1101 tcp dport 1-65535 redirect to :12345
    }
}
EOF

# Optional one-way frontend preview forwarder (Gateway :8090 -> Sandbox :preview.sandbox_port)
PREVIEW_PORT="$(python3 -c 'import yaml; p=yaml.safe_load(open("/etc/fclaude/profile.yaml")) or {}; pr=p.get("preview") or {}; print(int(pr.get("sandbox_port", 5173)) if pr.get("enabled") else "")')"
if [[ -n "${PREVIEW_PORT}" ]]; then
    SANDBOX_IP="${FCLAUDE_SANDBOX_IP:-10.200.10.10}"
    nft insert rule inet fclaude_lock output meta skuid 0 ip daddr "${SANDBOX_IP}" tcp dport "${PREVIEW_PORT}" counter accept
    FCLAUDE_SANDBOX_IP="${SANDBOX_IP}" FCLAUDE_PREVIEW_TARGET_PORT="${PREVIEW_PORT}" \
        python3 /opt/gateway/preview_bridge.py >/var/log/fclaude/preview_bridge.log 2>&1 &
fi

# 7. Launch mitmweb or mitmdump as uid=mitm (1101)
MITM_BIN="mitmdump"
MITM_EXTRA_ARGS=()
MITMWEB_ENABLED="$(python3 -c 'import yaml; p=yaml.safe_load(open("/etc/fclaude/profile.yaml")); print("1" if (p.get("mitmweb") or {}).get("enabled", True) else "0")')"
MITMWEB_PASS="$(python3 -c 'import yaml; p=yaml.safe_load(open("/etc/fclaude/profile.yaml")); print((p.get("mitmweb") or {}).get("password") or "")')"

if [[ "${MITMWEB_ENABLED}" == "1" ]]; then
    MITM_BIN="mitmweb"
    MITM_EXTRA_ARGS+=(--web-host 0.0.0.0 --web-port 8082 --no-web-open-browser)
    if [[ -n "${MITMWEB_PASS}" ]]; then
        MITM_EXTRA_ARGS+=(--set "web_password=${MITMWEB_PASS}")
    fi
fi

# Build ignore_hosts regex from profile passthrough_domains
IGNORE_REGEX="$(python3 - <<'PY'
import re, yaml
p = yaml.safe_load(open("/etc/fclaude/profile.yaml")) or {}
doms = (p.get("network_policy") or {}).get("passthrough_domains") or []
if doms:
    parts = [r"(^|\.)" + re.escape(d.lstrip(".")) + r"$" for d in doms if d]
    print("(" + "|".join(parts) + ")")
PY
)"
if [[ -n "${IGNORE_REGEX}" ]]; then
    MITM_EXTRA_ARGS+=(--ignore-hosts "${IGNORE_REGEX}")
fi

echo "[gateway] Starting ${MITM_BIN} in transparent mode on :8080..."
# Make the current loopback management URL available immediately after a restart.
PYTHONUNBUFFERED=1 gosu mitm "${MITM_BIN}" \
    --mode transparent \
    --listen-host 0.0.0.0 \
    --listen-port 8080 \
    --set "confdir=${MITM_CONFDIR}" \
    --set "block_global=false" \
    --set "ssl_insecure=false" \
    --set "http2=true" \
    -s /opt/gateway/addons/gateway_addons.py \
    "${MITM_EXTRA_ARGS[@]}" &
MITM_PID=$!
wait_listener "$DNS_PID" 5353
wait_listener "$UTLS_PID" 18080
wait_listener "$MITM_PID" 8080
kill -0 "$XRAY_PID" "$DNS_PID" "$UTLS_PID" "$MITM_PID"
# The forward and output policies stay closed throughout the entire lifetime.
# The regular input policy is already installed. Release the bootstrap gate last.
nft -f - <<'OPEN'
flush chain inet fclaude_lock input
delete chain inet fclaude_lock input
OPEN
install -m 644 "${MITM_CONFDIR}/mitmproxy-ca-cert.pem" "${CA_EXPORT_DIR}/gateway-ca.crt"
touch /run/fclaude/ready
echo "[gateway] Ready: proxy verified, policy active."
# This script is PID 1. Exiting tears down the gateway namespace on worker failure.
trap 'exit 1' TERM INT
wait -n "$XRAY_PID" "$DNS_PID" "$UTLS_PID" "$MITM_PID" || true
rm -f /run/fclaude/ready
echo "[gateway] Required service exited. Stopping gateway." >&2
exit 1
