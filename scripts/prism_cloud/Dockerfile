# Common development image for AMD64 and ARM64.
FROM node:22.24.0-bookworm-slim AS node
FROM ubuntu:24.04
ARG PRISM_UID=1000
COPY --from=node /usr/local/ /usr/local/
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        bash ca-certificates curl git jq tmux procps passwd ripgrep gcc libc6-dev \
        python3 python3-pip python3-venv python3-numpy python3-scipy python3-mpmath python3-sympy \
        openssl util-linux xz-utils tzdata libatomic1 \
    && rm -rf /var/lib/apt/lists/* \
    && if id ubuntu >/dev/null 2>&1; then usermod -l node -d /home/node -m ubuntu && groupmod -n node ubuntu; \
       else useradd -m -u 1000 -s /bin/bash node; fi \
    && if [ "$PRISM_UID" != 1000 ]; then usermod -u "$PRISM_UID" node; fi \
    && printf '%s\n' '#!/bin/sh' 'exec "$@"' > /usr/local/bin/enter-dev \
    && chmod 755 /usr/local/bin/enter-dev \
    && install -d -o node /opt/prism /workspace \
    && ln -s /opt/prism/bin/claude /usr/local/bin/claude \
    && node --version && tmux -V
USER node
WORKDIR /workspace
ENV HOME=/home/node
RUN npm install --no-audit --no-fund --prefix /opt/prism -g @anthropic-ai/claude-code@2.1.358 \
    && claude --version && npm cache clean --force
CMD ["sleep","infinity"]
