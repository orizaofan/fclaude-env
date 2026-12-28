#!/bin/bash
# Sent as a fixed SSH command. Only the checksummed archive travels over stdin.
set -euo pipefail
umask 077
export LC_ALL=C PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin
unset DOCKER_HOST DOCKER_CONTEXT
exec 3>&1
exec >/dev/null 2>&1
step() { printf 'PRISM %s\n' "$1" >&3; }
stop() { step "$1"; exit 1; }
admin() {
    if (( EUID == 0 )); then "$@"; else /usr/bin/sudo -n -- "$@"; fi
}
step check
[[ $(uname -s) == Linux && -d /run/systemd/system && -r /etc/os-release ]] || stop os
. /etc/os-release
case "$ID:$VERSION_ID" in
    ubuntu:22.04|ubuntu:24.04|debian:12|debian:13) ;;
    *) stop os ;;
esac
case "$(uname -m)" in x86_64|aarch64) ;; *) stop os ;; esac
account=$(id -un)
[[ $account =~ ^[a-z_][a-z0-9_-]*$ && $HOME =~ ^/[a-zA-Z0-9/_-]+$ && -w $HOME ]] || stop account
project="$HOME/fclaude"
unit=prism-console.service
dest="/etc/systemd/system/$unit"
exec 9<"$HOME"
flock -n 9 || stop busy
verify() {
    step verify
    systemctl is-active --quiet "$unit"
    systemctl is-enabled --quiet "$unit"
    cd "$project"
    result=$(timeout 90 python3 -B scripts/fclaude.py verify)
    case "$result" in
        auth$'\n'configured) step auth; step configured ;;
        login$'\n'configured) step login; step configured ;;
        auth$'\n'unconfigured) step auth; step unconfigured ;;
        login$'\n'unconfigured) step login; step unconfigured ;;
        *) return 1 ;;
    esac
    if [[ -f scripts/prism_health.py ]]; then
        checks=$(timeout 500 python3 -B scripts/prism_health.py acceptance) || stop health
        case "$checks" in
            complete|offline|partial) step "$checks" ;;
            *) stop health ;;
        esac
    fi
    step done
}
if [[ -e "$project" || -L "$project" ]]; then
    [[ ! -L "$project" && -f "$project/.prism-standard-v1" ]] || stop conflict
    cat >/dev/null
    verify
    exit 0
fi
if [[ -e "$dest" || -L "$dest" || -d "$dest.d" ]] || systemctl cat "$unit" || (echo >/dev/tcp/127.0.0.1/18083); then
    stop conflict
fi
admin true || stop privilege
if command -v docker; then
    [[ -x /usr/bin/docker ]] && admin docker info || stop docker
    if admin docker container inspect fclaude-sandbox; then stop conflict; fi
elif [[ -d /var/lib/docker || -S /var/run/docker.sock ]]; then
    stop docker
fi
(( $(df -Pk "$HOME" /var | awk 'NR>1 {print $4}' | sort -n | head -1) >= 4194304 )) || stop space
stage=$(mktemp -d "$HOME/.prism-install.XXXXXXXX")
created=0
installed=0
cid=
cleanup() {
    trap - EXIT HUP TERM INT
    set +e
    if (( installed )); then
        admin systemctl disable --now "$unit"
        admin rm -f -- "$dest"
        admin systemctl daemon-reload
    fi
    if [[ -n "$cid" ]]; then admin docker rm -f "$cid"; fi
    if (( created )); then
        # Preserve user data if a connection arrived during verification.
        mv -T -- "$project" "$stage/recovery" && return
    fi
    rm -rf -- "$stage"
}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
step upload
cat > "$stage/prism.tgz"
exec </dev/null
echo "__SHA256__  $stage/prism.tgz" | sha256sum -c -
mkdir "$stage/app"
tar -xzf "$stage/prism.tgz" -C "$stage/app" --no-same-owner
rm "$stage/prism.tgz"
step packages
packages=()
for pkg in tmux python3 python3-cryptography ca-certificates; do
    if ! dpkg-query -W -f='${Status}' "$pkg" | grep -qx 'install ok installed'; then packages+=("$pkg"); fi
done
if [[ ! -x /usr/bin/docker ]]; then packages+=(docker.io); fi
if (( ${#packages[@]} )); then
    admin apt-get -o Acquire::Retries=2 update
    admin env DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l apt-get -y --no-remove \
        --no-install-recommends install "${packages[@]}"
fi
if ! systemctl is-active --quiet docker; then admin systemctl enable --now docker; fi
admin docker info || stop docker
if admin docker container inspect fclaude-sandbox; then stop conflict; fi
python3 -c 'import socket; socket.socket().bind(("127.0.0.1",18083))' || stop conflict
step build
uid=$EUID
if (( uid == 0 )); then uid=1000; fi
base_tag=$(sha256sum "$stage/app/image/Dockerfile" | cut -c1-12)
admin docker build --build-arg "PRISM_UID=$uid" --iidfile "$stage/image" -t "prism-tools:$base_tag" "$stage/app/image"
image=$(admin cat "$stage/image")
runtime=__RUNTIME__
if [[ $runtime == prism-runsc ]]; then
    admin python3 -IB "$stage/app/scripts/prism_runsc.py" || stop runtime
fi
cp "$stage/app/scripts/prism_cloud/model.py" "$stage/app/scripts/prism_model.py"
step start
mkdir -p "$stage/app"/{bin,.runtime/{home,workspace,airlock}}
python3 -B "$stage/app/scripts/prism_xray.py"
if (( EUID == 0 )); then
    chown "$uid" "$stage/app/.runtime/"{home,workspace}
else
    printf '%s\n' '#!/bin/sh' 'exec /usr/bin/sudo -n -- /usr/bin/docker "$@"' > "$stage/app/bin/docker"
    chmod 700 "$stage/app/bin/docker"
fi
mkdir "$project" || stop conflict
created=1
mv "$stage/app/"{bin,scripts,image,.runtime} "$project/"
mkdir -m 711 "$project/.runtime/net"
chmod 444 "$project/scripts/prism_wire.py"
cid=$(admin docker create --runtime "$runtime" --name fclaude-sandbox --restart unless-stopped --init \
    --memory 2g --cpus 1 --pids-limit 512 \
    --cap-drop ALL --security-opt no-new-privileges \
    --network none --env HTTP_PROXY=http://127.0.0.1:17891 --env HTTPS_PROXY=http://127.0.0.1:17891 \
    --env http_proxy=http://127.0.0.1:17891 --env https_proxy=http://127.0.0.1:17891 \
    --env NO_PROXY=localhost,127.0.0.1 --env no_proxy=localhost,127.0.0.1 \
    --mount "type=bind,readonly,src=$project/.runtime/net,dst=/run/prism" \
    --mount "type=bind,readonly,src=$project/scripts/prism_wire.py,dst=/opt/prism_wire.py" \
    --mount "type=bind,src=$project/.runtime/home,dst=/home/node" \
    --mount "type=bind,src=$project/.runtime/workspace,dst=/workspace" "$image" \
    /usr/bin/python3 -IB /opt/prism_wire.py serve)
admin docker start "$cid"
admin sh -c 'set -C; umask 022; cat > "$1"' sh "$dest" <<UNIT
[Unit]
Description=Prism standard console
After=docker.service
Requires=docker.service
[Service]
User=$account
WorkingDirectory=$project
Environment=PATH=$project/bin:/usr/local/bin:/usr/bin:/bin
EnvironmentFile=-$HOME/.config/prism/translation.env
ExecStart=/usr/bin/python3 -B scripts/airlock_server.py --profile-name prism-standard --projects-dir $project/.runtime/home/.claude/projects --mirror-log $project/.runtime/airlock/mirror.jsonl --token-file $project/.runtime/airlock/token --bind-host 127.0.0.1 --bind-port 18083
UMask=0077
Restart=on-failure
RestartSec=3
[Install]
WantedBy=multi-user.target
UNIT
installed=1
admin systemctl daemon-reload
admin systemctl enable --now "$unit"
verify
touch "$project/.prism-standard-v1"
trap - EXIT HUP TERM INT
rm -rf -- "$stage"
