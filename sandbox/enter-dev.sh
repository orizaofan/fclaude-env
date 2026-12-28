#!/usr/bin/env bash
set -euo pipefail

# Enters a clean, zero-capability 'dev' environment inside the sandbox.
# Strips all FCLAUDE_* / proxy env vars and drops the full capability bounding set.

ENV_ARGS=()
if [[ -f /etc/profile.d/dev-env.sh ]]; then
    while IFS= read -r line; do
        [[ "${line}" == export\ * ]] || continue
        kv="${line#export }"
        ENV_ARGS+=("${kv}")
    done < /etc/profile.d/dev-env.sh
fi

if [[ $# -eq 0 ]]; then
    CMD=(/bin/bash -l)
else
    CMD=("$@")
fi

exec setpriv \
    --reuid=1000 \
    --regid=1000 \
    --init-groups \
    --inh-caps=-all \
    --ambient-caps=-all \
    --bounding-set=-all \
    env -i "${ENV_ARGS[@]}" "${CMD[@]}"
