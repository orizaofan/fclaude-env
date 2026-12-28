#!/usr/bin/env bash
set -euo pipefail

# Runs briefly as PID 1 root inside gVisor to apply profile state, install gateway CA,
# scrub Docker container artifacts, point default route & DNS at gateway, then drops all
# capabilities and execs `/sbin/init` as PID 1.

GATEWAY_IP="${FCLAUDE_GATEWAY_IP:-10.200.10.2}"
TARGET_TZ="${FCLAUDE_TZ:-America/New_York}"
TARGET_LOCALE="${FCLAUDE_LOCALE:-en_US.UTF-8}"
TARGET_MACHINE_ID="${FCLAUDE_MACHINE_ID:-}"
CA_STAGED="/tmp/.local-root-ca.crt"

# 1. Remove Docker container marker file
rm -f /.dockerenv

# 2. Install staged gateway public CA into system trust store and wipe staging file
for _ in $(seq 1 40); do
    if [[ -s "${CA_STAGED}" ]]; then
        break
    fi
    sleep 0.1
done
if [[ ! -s "${CA_STAGED}" ]]; then
    echo "[sandbox-init] ERROR: Staged gateway CA not found at ${CA_STAGED}" >&2
    exit 1
fi
cp "${CA_STAGED}" /usr/local/share/ca-certificates/system-local-root.crt
rm -f "${CA_STAGED}"
chmod 644 /usr/local/share/ca-certificates/system-local-root.crt
update-ca-certificates --fresh >/dev/null 2>&1

# 3. Apply timezone & locale
if [[ -f "/usr/share/zoneinfo/${TARGET_TZ}" ]]; then
    ln -sf "/usr/share/zoneinfo/${TARGET_TZ}" /etc/localtime
    echo "${TARGET_TZ}" > /etc/timezone
fi

# 4. Apply deterministic machine-id
if [[ -n "${TARGET_MACHINE_ID}" ]]; then
    printf "%s\n" "${TARGET_MACHINE_ID}" > /etc/machine-id
    mkdir -p /var/lib/dbus
    printf "%s\n" "${TARGET_MACHINE_ID}" > /var/lib/dbus/machine-id
fi

# 5. Route all egress and DNS strictly through the gateway inside gVisor Netstack
ip route replace default via "${GATEWAY_IP}"
printf "nameserver %s\n" "${GATEWAY_IP}" > /etc/resolv.conf

# 6. Persist sanitized runtime environment for unprivileged 'dev' sessions
cat > /etc/profile.d/dev-env.sh <<EOF
export HOME=/home/dev
export USER=dev
export LOGNAME=dev
export SHELL=/bin/bash
export TERM=xterm-256color
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export TZ=${TARGET_TZ}
export LANG=${TARGET_LOCALE}
export LC_ALL=${TARGET_LOCALE}
export NODE_EXTRA_CA_CERTS=/etc/ssl/certs/ca-certificates.crt
export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
export REQUESTS_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
export PIP_INDEX_URL=https://pypi.org/simple
export NPM_CONFIG_REGISTRY=https://registry.npmjs.org/
EOF
if [[ -n "${FCLAUDE_ANTHROPIC_PLACEHOLDER:-}" ]]; then
    echo "export ANTHROPIC_API_KEY=${FCLAUDE_ANTHROPIC_PLACEHOLDER}" >> /etc/profile.d/dev-env.sh
fi
chmod 644 /etc/profile.d/dev-env.sh

# Ensure workspace and persisted Claude OAuth state ownership, then signal readiness
chown -R dev:dev /home/dev/.claude /home/dev/.claude.json 2>/dev/null || true
chown dev:dev /workspace /workspace/out 2>/dev/null || true
touch /run/sandbox-ready

# 7. Drop ALL capabilities (including bounding set) and exec minimal `/sbin/init` as PID 1
exec setpriv \
    --reuid=1000 \
    --regid=1000 \
    --init-groups \
    --inh-caps=-all \
    --ambient-caps=-all \
    --bounding-set=-all \
    env -i \
    HOME=/home/dev \
    USER=dev \
    TZ="${TARGET_TZ}" \
    LANG="${TARGET_LOCALE}" \
    LC_ALL="${TARGET_LOCALE}" \
    PATH=/usr/local/bin:/usr/bin:/bin \
    /sbin/init
