FROM ubuntu:24.04

ARG TARGETARCH=amd64
ENV DEBIAN_FRONTEND=noninteractive

# Base developer, math, compiler, and code-review toolchain on Ubuntu 24.04 LTS
# (1:1 distro match with stealth kernel `6.8.0-51-generic #52-Ubuntu`)
RUN apt-get update && apt-get install -y --no-install-recommends \
        bash \
        ca-certificates \
        curl \
        gcc \
        git \
        iproute2 \
        jq \
        libc6-dev \
        locales \
        openssl \
        procps \
        python3 \
        python3-mpmath \
        python3-numpy \
        python3-pip \
        python3-scipy \
        python3-sympy \
        python3-venv \
        ripgrep \
        tmux \
        tzdata \
        util-linux \
        xz-utils \
    && sed -i 's/^# *en_US.UTF-8 UTF-8/en_US.UTF-8 UTF-8/' /etc/locale.gen \
    && sed -i 's/^# *en_GB.UTF-8 UTF-8/en_GB.UTF-8 UTF-8/' /etc/locale.gen \
    && sed -i 's/^# *ja_JP.UTF-8 UTF-8/ja_JP.UTF-8 UTF-8/' /etc/locale.gen \
    && sed -i 's/^# *de_DE.UTF-8 UTF-8/de_DE.UTF-8 UTF-8/' /etc/locale.gen \
    && locale-gen \
    && rm -rf /var/lib/apt/lists/*

# Install official Node.js 22 LTS tarball with SHA-256 verification (leaves zero 3rd-party APT repo files)
RUN set -eux; \
    case "${TARGETARCH}" in \
        amd64) NODE_ARCH="x64" ;; \
        arm64) NODE_ARCH="arm64" ;; \
        *) echo "Unsupported arch: ${TARGETARCH}"; exit 1 ;; \
    esac; \
    cd /tmp; \
    curl -fsSLO "https://nodejs.org/dist/latest-v22.x/SHASUMS256.txt"; \
    TARBALL="$(awk "/linux-${NODE_ARCH}\\.tar\\.xz$/ {print \$2; exit}" SHASUMS256.txt)"; \
    test -n "${TARBALL}"; \
    curl -fsSLO "https://nodejs.org/dist/latest-v22.x/${TARBALL}"; \
    grep " ${TARBALL}\$" SHASUMS256.txt | sha256sum -c -; \
    tar -xJf "${TARBALL}" -C /usr/local --strip-components=1 --no-same-owner; \
    rm -f /tmp/SHASUMS256.txt "/tmp/${TARBALL}"; \
    node --version; \
    npm --version

# Normalize default uid-1000 'ubuntu' user into neutral 'dev'
RUN if id -u ubuntu >/dev/null 2>&1; then \
        usermod -l dev -d /home/dev -m ubuntu && groupmod -n dev ubuntu; \
    elif ! id -u dev >/dev/null 2>&1; then \
        groupadd -g 1000 dev && useradd -u 1000 -g 1000 -m -s /bin/bash dev; \
    fi \
    && chsh -s /bin/bash dev \
    && mkdir -p /workspace/project /workspace/out /home/dev/.npm-global \
    && chown -R dev:dev /workspace /home/dev

# Standard official upstream registries (no regional mirror leakage)
RUN npm config set registry https://registry.npmjs.org/ --global \
    && corepack enable || true

# Pre-install Claude Code CLI globally
RUN npm install -g @anthropic-ai/claude-code \
    && npm cache clean --force

# Clean git defaults (neutral author, no host metadata)
RUN git config --system init.defaultBranch main \
    && git config --system user.name "Developer" \
    && git config --system user.email "dev@localhost"

COPY tiny_init.c /tmp/tiny_init.c
RUN gcc -O2 -s /tmp/tiny_init.c -o /sbin/init \
    && rm -f /tmp/tiny_init.c \
    && chmod 755 /sbin/init

COPY entrypoint.sh /usr/local/sbin/sandbox-init
COPY enter-dev.sh /usr/local/bin/enter-dev
COPY probe/audit_fingerprint.py /usr/local/lib/fclaude-probe.py
RUN chmod 755 /usr/local/sbin/sandbox-init /usr/local/bin/enter-dev /usr/local/lib/fclaude-probe.py

WORKDIR /workspace
ENTRYPOINT ["/usr/local/sbin/sandbox-init"]
