#!/bin/sh
# Local-only forwarding. Do not put the service token in the browser URL.
set -eu
if [ -t 1 ]; then
    printf '\033]0;Prism Console · 棱镜控制台\007'
    printf '  ◢  Prism Console · 棱镜控制台\n'
fi
cd "$(dirname "$0")"
umask 077
exec /usr/bin/python3 -B scripts/prism_hosts.py web "$@"
