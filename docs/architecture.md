# Linux gateway architecture

[Standard installation](../README.md#运行架构) · [Configuration](configuration.md) · [Gateway installation](guide.md#linux-gateway-installation)

This document describes the Linux dual-network gateway. The standard installer uses a separate socket-based design.

## 1. Design Goals

`fclaude` provides a configurable, privacy-preserving, network-observable execution environment for AI coding/math agents (such as Claude Code) on Linux hosts using **gVisor (`runsc`)** and a **dual-network transparent MITM gateway**.

Core objectives:
1. **Environment Fingerprint Control**: All region, locale, timezone, identity, hostname, MAC address, and package-registry parameters are driven by a single consistent `profile.yaml`.
2. **Network routing**: The sandbox has no direct route to the host or internet. All DNS, HTTP, and HTTPS traffic is transparently intercepted by an external trusted gateway (`nftables` + `dns_guard` + `mitmproxy` + `xray-core`).
3. **Residential Upstream Support (3x-ui VLESS)**: The gateway natively parses standard 3x-ui `vless://` share URIs (Reality / TLS / WS / gRPC / xhttp / XTLS-Vision) as well as `socks5://`, `ss://`, `http://` and `https://` proxy settings, routing both DNS and TCP egress exclusively through the configured upstream.
4. **Behavior & Credential Containment**:
   - When configured, the gateway replaces an exact placeholder with its own key only for a matching HTTPS injection host. Credentials supplied directly to an application remain visible to that application.
   - Non-53 UDP (QUIC, STUN, WebRTC), private networks, cloud metadata (`169.254.169.254`), and IPv6 are dropped at the gateway.
   - Sandbox drops all Linux capabilities (including bounding set) via `setpriv` before starting the unprivileged `dev` user.
   - The HTTP JSONL log records gateway observations. It omits query strings and bodies and redacts request header values. DNS logs and live mitmweb flows have separate visibility and retention.

## 2. Network & Isolation Topology

```text
┌────────────────────────────────────────────────────────┐
│  Sandbox Container (--runtime=runsc, systrap)          │
│  Network: fclaude-internal ONLY (Docker --internal)    │
│  IP: 10.200.10.10 | MAC: <profile.network.mac>         │
│  IPv6: disabled | No HTTP_PROXY env by default         │
│  User: dev (uid 1000, zero capabilities)               │
└───────────────────────────┬────────────────────────────┘
                            │ default route -> 10.200.10.2
                            ▼
┌────────────────────────────────────────────────────────┐
│  Gateway Container (runc, CAP_NET_ADMIN)               │
│  NIC 1: fclaude-internal (10.200.10.2)                 │
│  NIC 2: fclaude-egress   (outbound to VLESS server)    │
│                                                        │
│  [nftables prerouting (internal NIC)]                  │
│   - DROP private/metadata/IPv6/non-53 UDP              │
│   - TCP/UDP :53   -> dns_guard (:5353, uid:dnsguard)   │
│   - TCP :80,:443  -> mitmproxy (:8080, uid:mitm)       │
│                                                        │
│  [dns_guard.py]                                        │
│   - Domain policy check + TTL cache + JSONL audit      │
│   - DoH (RFC 8484 HTTPS/443) via xray SOCKS5 (:10808)  │
│                                                        │
│  [mitmproxy transparent + 7 Python Addons (uid:mitm)]  │
│   - outbound / policy_guard / telemetry_audit          │
│   - header_normalizer / cred_injector / utls_upstream  │
│   - audit_sink (with 10 MiB atomic JSONL rotation)     │
│                                                        │
│  [utls-relay (uid:utls, 127.0.0.1:18080)]              │
│   - refraction-networking/utls (Chrome/Firefox/iOS JA4)│
│   - HTTP/2 multiplexing & SSE flush -> SOCKS5 (:10808) │
│                                                        │
│  [nftables fclaude_lock output]                        │
│   - ONLY skuid == xray allowed to pinned upstream IP   │
│   - All other direct egress dropped (default deny)│
│                                                        │
│  [xray-core (uid:xray)]                                │
│   - Parses vless:// / ss:// (SS-2022) / socks5://      │
│   - Optional 2-hop dialerProxy (transit -> residential)│
│                                                        │
│  [Control / UI (bound to 127.0.0.1 on host)]           │
│   - mitmweb UI: 127.0.0.1:18082                        │
└────────────────────────────────────────────────────────┘
```

## 3. Consistency Invariants (Pre-flight Checks)

Before starting a session, the gateway runs a pre-flight check through the configured upstream:
- Verifies upstream connectivity and external IPv4.
- Checks GeoIP country / timezone against `profile.yaml` (`expected_country`, `timezone`).
- Fails closed (or warns when `strict_geo_check: false`) if the upstream exit disagrees with the profile.

## 4. Layer B deployment

The public repository ships a [manual build template](build-runsc-stealth.yml).
Standard installation does not need this build. To use it in your own fork,
review the template and copy it to `.github/workflows/build-runsc-stealth.yml`.
Run it manually from Actions. A run on `main` also replaces the
`runsc-stealth-dist` distribution branch in that repository.

The manual GitHub Actions build applies the Sentry patch to the selected
gVisor revision and builds the upstream `//:release` target. Keep the entire
artifact together. The kernel code runs in `gvisor-bin/gvisor_sentry`, so
the main executable alone is insufficient.

Extract the artifact into `dist/` on the host and run from the project root:

```bash
(cd dist && sha256sum -c runsc-stealth-linux-amd64.sha256 && sha256sum -c gvisor-bin.sha256)
bash scripts/install-stealth-runsc.sh ~/fclaude/dist/runsc-stealth-linux-amd64
python3 scripts/fclaude.py up --profile profiles/tw-res-dev.yaml
docker inspect --format '{{.HostConfig.Runtime}} {{.State.Status}}' fclaude-sandbox
python3 scripts/fclaude.py probe
```

The installer validates and registers an additional Docker runtime backed by
`/usr/local/lib/fclaude/runsc-stealth` and its own sibling `gvisor-bin/`.
It reloads Docker in place. A failed registration rolls back the files and
daemon configuration. The original `runsc` and the default `runc` stay in place.
Check that Docker reports `runsc-stealth running` because the launcher can
fall back to the original runtime if the new runtime is unavailable.

Keep gateway credentials in the ignored `.secrets.env` with mode 0600. A blank
`identity.machine_id` uses the optional local file
`.runtime/profiles/<profile-file-stem>/machine-id` or generates a fresh ID.
The active Layer B settings in `/etc/fclaude/stealth.json` apply to new
sandboxes using the custom runtime on this host. Treat raw probe and startup
output as private because it can contain the egress address or local UI token.

## Sensitive outbound requests

`tw-res-dev` enables `network_policy.sensitive_hosts`. Only the listed HTTPS
hostnames on port 443 with matching client SNI may receive request bodies,
the credential headers or query parameters defined in `gateway/addons/outbound.py`.
Unlisted sites can still receive ordinary requests under the existing domain
policy. An empty list permits no sensitive destinations. Omitting the field
in a valid network policy keeps the previous behavior. This can affect logins,
package publishing and POST requests to unlisted services. Trust applies to
the whole listed origin. Values do not get classified by owner or credential type.

Keep additional provider hostnames in a deployment-specific private override
file at `.runtime/profiles/<profile-name>/profile.override.yaml` (ignored by
git, chmod `0600`). `fclaude.py up` automatically deep-merges that overlay into
the active gateway profile on every start. Deployment-specific private gateway
addons and credentials placed under `.runtime/gateway-addons/*.py` and
`.runtime/gateway-secrets/*.secret` are automatically mounted read-only at
`/etc/fclaude/private-addons` (loaded after `OutboundGuard` and before
`UtlsUpstream`) and staged into `/etc/fclaude/*.secret` (`mitm:mitm`, `0600`),
so private protocol adapters survive gateway image rebuilds and restarts
without putting private hosts or credentials into tracked files.

The gateway returns 403 for blocked requests and links HTTP and policy events
with `flow_id`. `incoming_headers` records names at entry, while `req_headers`
records names at the gateway response or error hook with values redacted.
Neither field establishes what downstream intermediaries or recipients saw.
A TCP or TLS connection may already exist at the point of refusal. Unknown
headers, unrecognized query names, URL paths, DNS and traffic outside the
HTTP inspection path are outside the scope of the credential filter.
Historical logs and live mitmweb captures may still contain private data.

Run the gateway regression suite from the repository root with the gateway
image available locally. The isolated container only contacts loopback fixtures.

```bash
docker run --rm --network none --add-host model.test:127.0.0.1 \
  --add-host sink.test:127.0.0.1 --read-only --tmpfs /tmp \
  --user 1101:1101 --cap-drop ALL --security-opt no-new-privileges \
  -e HOME=/tmp -e OFFLINE_GATEWAY_TEST=1 \
  -v "$PWD/gateway:/src/gateway:ro" -v "$PWD/profiles:/src/profiles:ro" \
  --entrypoint python3 fclaude-gateway:latest -B /src/gateway/tests/test_privacy.py
```

## Proxy-only startup

Supply a valid upstream in the ignored secrets file or in a private profile.
An explicitly empty environment override fails even when a profile URI exists.
Missing, unresolved, malformed and direct configurations cannot start the gateway.
Raw IP forwarding is disabled. The gateway installs default-drop rules before
starting services. During bootstrap, Docker DNS can resolve the proxy host.
The gateway pins one IPv4 address for that run. Only the Xray user may open
external TCP connections to the selected upstream address and port. A change
to the upstream address requires restarting the gateway.

A verified TLS response through the proxy is mandatory. If the connectivity
service is unavailable, the gateway refuses to open, even when the proxy itself
works. The optional region check cannot waive connectivity. The controller
requires a fresh public CA export and the internal readiness marker. If any
required worker exits, the gateway stops. A subsequent startup repeats the
checks. An old DNS cache entry does not authorize a new connection.

## 5. Outbound TLS / HTTP/2 Mimicry (`utls-relay`)

By default, Python/OpenSSL inside `mitmproxy` emits a recognizable non-browser
JA3/JA4 ClientHello and HTTP/1.1 framing. When `utls.enabled: true` is set in
`profile.yaml` (`fingerprint`: `chrome`, `firefox`, `ios`, or `randomized`),
`gateway/addons/utls_upstream.py` forwards inspected HTTPS requests (excluding
WebSocket `Upgrade` flows) over loopback (`127.0.0.1:18080`, authenticated via a
per-boot `/run/fclaude/utls.token`) to `gateway/utls-relay` (`uid 1104`).

`utls-relay` dials the upstream SOCKS5 listener (`127.0.0.1:10808`), performs a
genuine `refraction-networking/utls` handshake (`HelloChrome_Auto` by default,
matching BoringSSL/Chromium cipher, extension, ALPN `h2,http/1.1`, and curve
layout), multiplexes requests over persistent HTTP/2 connections, flushes SSE
(`text/event-stream`) chunks immediately, and strips internal `X-Fclaude-*`
headers while `audit_sink.py` restores the true destination origin and records
the negotiated upstream HTTP version.

## 6. Invisible Kernel Behavior Guard (`seccheck` Circuit-Breaker)

`scripts/seccheck_sink.py` attaches to gVisor Sentry's host-side
`SEQPACKET` trace session (`container/execve`, `syscall/connect`,
`container/exit`) with zero trace artifacts inside the guest PID, mount, or
network namespaces.

When `behavior_policy` is configured in `profile.yaml`:
- `auto_trace: true` automatically starts the host sink during `fclaude.py up`.
- `BehaviorGuard` evaluates every kernel event in real time against
  `blocked_binaries` (basename and full path), `max_exec_per_5s` fork-burst
  thresholds, and unexpected RFC1918/link-local `connect(2)` targets.
- Violations are persisted to `.runtime/logs/behavior.jsonl` (viewable via
  `fclaude.py trace logs --violations-only`) and immediately trigger the
  configured host action (`alert`, `pause` via `docker pause`, or `kill` via
  `docker kill`). A paused sandbox can be inspected and resumed cleanly with
  `python3 scripts/fclaude.py resume`.

## 7. Host-Side Semantic Airlock (`airlock_core.py` / `airlock_server.py`)

The optional translation service runs on the host. The translator key stays on the host. The sandbox receives the submitted text, and the translation service can see the text sent to it.

- **Final-Output-Only Outbound Mirror**: `ClaudeTranscriptWatcher` tails Claude
  Code's host-mounted `.jsonl` session transcript (`.runtime/profiles/<name>/claude-dir/projects/`),
  deterministically skipping `thinking`, `tool_use` (`Bash`, `Edit`, `Read`, etc.),
  `tool_result`, subagent sidechains, and intermediate tool narration. Only
  settled final assistant text answers (`stop_reason == "end_turn"`) are sent to
  the configured OpenAI-compatible backend directly from the host. The provider
  sees the host egress IP. Set `FCLAUDE_TRANSLATE_WIRE_API=responses` for
  `/v1/responses` or use the default `chat` for `/v1/chat/completions`.
  `FCLAUDE_TRANSLATE_API_KEY_FILE` accepts an absolute or project-relative path
  to a private key file when `FCLAUDE_TRANSLATE_API_KEY` is unset.
- **1:1 Placeholder Shielding**: Fenced code/shell blocks, inline `` `commands` ``,
  LaTeX math (`$$...$$`, `\[...\]`, `$...$`, `\(...\)`), and URLs are frozen into
  deterministic `⟦FCL_*⟧` tokens before translation and verified 1:1 upon restoration
  (with 1 automatic repair retry).
- **Inbound Prompt Translation & Command Passthrough**: Slash commands (`/compact`),
  shell escapes (`!cmd`), and confirmation keys (`y`, `n`, `1`–`9`) bypass
  translation verbatim; natural-language prompts are translated to `airlock.sandbox_language`
  (`en-US` by default) and injected into the sandbox's `tmux` session (`bracketed paste`)
  or headless `claude -p`. Studio checks the active pane and foreground executable
  before automatic delivery. Unknown state, copy mode and unrelated Node/Bun
  processes block delivery. The current tmux integration expects native Claude
  Code at `/usr/local/bin/claude`.
- **Dual Interfaces**: Token-authenticated loopback Web UI (`127.0.0.1:18083`)
  with KaTeX math rendering & side-by-side original/translated panes, plus pure
  terminal CLI (`fclaude.py mirror --follow` and `fclaude.py say`).
