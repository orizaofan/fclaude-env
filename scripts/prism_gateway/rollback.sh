#!/bin/bash
set -euo pipefail
export PATH=$PWD/bin:$PATH
root=$PWD/.runtime/prism-audit
old=$(cat "$root/old.id")
test "$(docker inspect -f '{{.Id}}' "$old")" = "$old"
current=$(docker inspect -f '{{.Id}}' fclaude-sandbox 2>/dev/null || true)
if [[ "$current" != "$old" ]]; then
    if [[ -n "$current" ]]; then
        test "$current" = "$(cat "$root/fclaude-sandbox.id")"
        docker stop -t 20 "$current" >/dev/null
        docker update --restart=no "$current" >/dev/null
        docker rename "$current" "prism-audit-rollback-${current:0:12}"
    fi
    docker rename "$old" fclaude-sandbox
fi
if [[ "$(docker inspect -f '{{.HostConfig.RestartPolicy.Name}}' "$old")" != unless-stopped ]]; then
    docker update --restart=unless-stopped "$old" >/dev/null
fi
docker start "$old" >/dev/null
g=$(cat "$root/gateway.id")
docker update --restart=no "$g" >/dev/null
docker stop -t 4 "$g" >/dev/null
if [[ -e "$root/behavior-installed" ]]; then
    if ((EUID)); then sudo -n systemctl disable --now prism-behavior; else systemctl disable --now prism-behavior; fi
fi
if [[ -s "$root/fclaude-sandbox.id" ]]; then mv "$root/fclaude-sandbox.id" "$root/retired.id"; fi
echo "Prior container restored. Shared home and workspace preserved."
