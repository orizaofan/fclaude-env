#!/bin/sh
set -eu
cd "$(dirname "$0")"
umask 077
if [ -t 1 ]; then
    printf '\033]0;Prism · 棱镜本机\007'
fi
exec /usr/bin/python3 -B scripts/prism_mac.py "$@"
