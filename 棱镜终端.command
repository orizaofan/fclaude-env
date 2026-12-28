#!/bin/sh
# Host selection stays local, outside version control.
set -eu
if [ -t 1 ]; then
    printf '\033]0;Prism Terminal · 棱镜终端\007'
    printf '  ◢  Prism Terminal · 棱镜终端\n'
fi
cd "$(dirname "$0")"
host=${FCLAUDE_SSH_HOST:-}
if [ -z "$host" ] || [ "${1:-}" = "--servers" ]; then
    exec /usr/bin/python3 -B scripts/prism_hosts.py tui "$@"
fi
case "$host" in ''|-*|*[!A-Za-z0-9_.-]*) echo 'Invalid SSH alias' >&2; exit 1;; esac
if [ -t 1 ]; then
    printf '\033]0;Prism · %s\007' "$host"
fi
studio_ssh() {
    if [ -x /usr/bin/pbcopy ] && [ -x /usr/bin/python3 ] && [ -r scripts/studio_mac.py ]; then
        /usr/bin/python3 -B scripts/studio_mac.py /usr/bin/ssh "$@"
    else
        /usr/bin/ssh "$@"
    fi
}
# Only reconnect the terminal transport. Never replay input or a submission.
set -- -tt -o ServerAliveInterval=10 -o ServerAliveCountMax=2 -o ConnectTimeout=10
case "$(printf '%s' "$host" | tr '[:upper:]' '[:lower:]')" in
    prism-mac.localhost)
        /usr/bin/python3 -B scripts/prism_mac.py wake
        set -- -F "$HOME/.prism-mac/ssh.conf" "$@"
        ;;
esac
viewer=$(/usr/bin/openssl rand -hex 12)
attempt=0
while :; do
    status=0
    studio_ssh "$@" "$host" "cd ~/fclaude && export PRISM_VIEWER=$viewer && exec python3 scripts/fclaude.py studio" || status=$?
    if [ "$status" -ne 255 ] || [ "$attempt" -ge 3 ]; then
        exit "$status"
    fi
    attempt=$((attempt + 1))
    printf '\n连接中断，正在重连棱镜终端 (%s/3)…\n' "$attempt" >&2
    sleep "$attempt"
    if [ "$attempt" -eq 1 ]; then
        set -- -o BatchMode=yes "$@"
    fi
done
