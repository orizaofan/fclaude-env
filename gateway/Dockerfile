FROM golang:1.24-bookworm AS utls-builder

WORKDIR /src
COPY utls-relay/go.mod utls-relay/main.go ./
RUN go mod tidy && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o /out/utls-relay .

FROM mitmproxy/mitmproxy:11.1.3

ARG XRAY_VERSION=25.3.6
ARG TARGETARCH=amd64

RUN apt-get update && apt-get install -y --no-install-recommends \
        nftables \
        iproute2 \
        curl \
        ca-certificates \
        unzip \
        dnsutils \
        python3-yaml \
        gosu \
    && rm -rf /var/lib/apt/lists/*

# Install Xray-core for 3x-ui VLESS / Shadowsocks-2022 / chain proxy
RUN set -eux; \
    case "${TARGETARCH}" in \
        amd64) XRAY_ARCH="64" ;; \
        arm64) XRAY_ARCH="arm64-v8a" ;; \
        *) echo "Unsupported arch: ${TARGETARCH}"; exit 1 ;; \
    esac; \
    curl -fsSL "https://github.com/XTLS/Xray-core/releases/download/v${XRAY_VERSION}/Xray-linux-${XRAY_ARCH}.zip" -o /tmp/xray.zip; \
    unzip -q /tmp/xray.zip xray geoip.dat geosite.dat -d /usr/local/share/xray/; \
    chmod +x /usr/local/share/xray/xray; \
    ln -s /usr/local/share/xray/xray /usr/local/bin/xray; \
    rm -f /tmp/xray.zip

COPY --from=utls-builder /out/utls-relay /usr/local/bin/utls-relay

# Dedicated UIDs so nftables `meta skuid` cleanly separates traffic stages:
#   uid 1101 (mitm)     -> hands HTTPS to utls-relay (:18080) or redirected to xray (:12345)
#   uid 1102 (xray)     -> exits strictly to pinned upstream proxy (no loop)
#   uid 1103 (dnsguard) -> queries upstream DoH via xray SOCKS5 (:10808)
#   uid 1104 (utls)     -> dials upstream TLS/H2 via uTLS over xray SOCKS5 (:10808)
RUN groupadd -g 1101 mitm && useradd -u 1101 -g 1101 -m -s /usr/sbin/nologin mitm \
 && groupadd -g 1102 xray && useradd -u 1102 -g 1102 -m -s /usr/sbin/nologin xray \
 && groupadd -g 1103 dnsguard && useradd -u 1103 -g 1103 -m -s /usr/sbin/nologin dnsguard \
 && groupadd -g 1104 utls && useradd -u 1104 -g 1104 -m -s /usr/sbin/nologin utls

# Install lightweight Python dependencies into mitmproxy's venv
RUN pip install --no-cache-dir pyyaml dnslib PySocks

WORKDIR /opt/gateway
COPY vless_to_xray.py dns_guard.py preflight.py preview_bridge.py view_budget.py entrypoint.sh /opt/gateway/
COPY addons/ /opt/gateway/addons/
RUN chmod 0755 /opt/gateway/entrypoint.sh && \
    chmod 0644 /opt/gateway/view_budget.py /opt/gateway/addons/gateway_addons.py

ENTRYPOINT ["/opt/gateway/entrypoint.sh"]
