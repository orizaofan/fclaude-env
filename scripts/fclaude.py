#!/usr/bin/env python3
"""fclaude control plane CLI.

Manages the dual-network gVisor sandbox + controllable MITM/VLESS gateway lifecycle.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import select
import signal
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent
STATE_DIR = ROOT / ".runtime"

INT_NET = "fclaude-internal"
EGR_NET = "fclaude-egress"
GW_NAME = "fclaude-gateway"
SB_NAME = "fclaude-sandbox"
GW_IMAGE = "fclaude-gateway:latest"
SB_IMAGE = "fclaude-sandbox:latest"
INT_SUBNET = "10.200.10.0/24"
GW_IP = "10.200.10.2"
SB_IP = "10.200.10.10"


def sh(cmd: list[str], check: bool = True, capture: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        check=check,
        text=True,
        capture_output=capture,
    )


def load_secrets_env() -> None:
    """Optionally load untracked .secrets.env (chmod 600) without overriding explicit env vars."""
    secrets_file = ROOT / ".secrets.env"
    if not secrets_file.exists():
        return
    for raw in secrets_file.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip("'\"")
        if k and k not in os.environ:
            os.environ[k] = v


def load_profile(path: Path) -> dict[str, Any]:
    with open(path, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def ensure_networks() -> None:
    existing = set(sh(["docker", "network", "ls", "--format", "{{.Name}}"], capture=True).stdout.splitlines())
    if INT_NET not in existing:
        sh(
            [
                "docker",
                "network",
                "create",
                "--driver",
                "bridge",
                "--internal",
                "--subnet",
                INT_SUBNET,
                INT_NET,
            ]
        )
    if EGR_NET not in existing:
        sh(["docker", "network", "create", "--driver", "bridge", EGR_NET])


def remove_container(name: str) -> None:
    sh(["docker", "rm", "-f", name], check=False, capture=True)


def cmd_build(args: argparse.Namespace) -> None:
    no_cache = ["--no-cache"] if args.no_cache else []
    print(f"[fclaude] Building {GW_IMAGE}...")
    sh(["docker", "build", *no_cache, "-t", GW_IMAGE, str(ROOT / "gateway")])
    print(f"[fclaude] Building {SB_IMAGE}...")
    sh(["docker", "build", *no_cache, "-t", SB_IMAGE, str(ROOT / "sandbox")])
    print("[fclaude] Build complete.")


def _load_or_init_machine_state(prof_state_dir: Path, ident: dict[str, Any], stealth_cfg: dict[str, Any]) -> tuple[str, float]:
    """Persist per-profile machine_id and virtual boot_epoch so uptime increases monotonically."""
    prof_state_dir.mkdir(parents=True, exist_ok=True)
    state_file = prof_state_dir / "machine_state.json"
    legacy_id_file = prof_state_dir / "machine-id"
    now = time.time()
    base_offset = float(stealth_cfg.get("uptime_offset_sec") or 412890.0)

    state: dict[str, Any] = {}
    if state_file.is_file():
        try:
            state = json.loads(state_file.read_text(encoding="utf-8")) or {}
        except Exception:
            state = {}

    cfg_mid = str(ident.get("machine_id") or "").strip()
    if cfg_mid:
        machine_id = cfg_mid
    elif state.get("machine_id"):
        machine_id = str(state["machine_id"])
    elif legacy_id_file.is_file():
        machine_id = legacy_id_file.read_text(encoding="ascii").strip()
    else:
        machine_id = secrets.token_hex(16)

    boot_epoch = float(state.get("boot_epoch") or (now - base_offset))
    if boot_epoch > now - 60.0:
        boot_epoch = now - base_offset

    state = {"machine_id": machine_id, "boot_epoch": boot_epoch}
    state_file.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")
    os.chmod(state_file, 0o600)
    return machine_id, round(max(60.0, now - boot_epoch), 2)


def _prepare_workspace_copy(src_path: str, profile_name: str) -> Path:
    """Create an isolated working copy of a repo with git remotes (`rh` hash) and hooks stripped."""
    src = Path(src_path).resolve()
    if not src.is_dir():
        raise FileNotFoundError(f"Workspace source directory not found: {src}")

    ws_root = STATE_DIR / "workspaces" / profile_name
    work_dir = ws_root / "work"
    if work_dir.exists():
        shutil.rmtree(work_dir)
    ws_root.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, work_dir, symlinks=True)

    git_dir = work_dir / ".git"
    if git_dir.is_dir():
        remotes = sh(["git", "-C", str(work_dir), "remote"], check=False, capture=True).stdout.splitlines()
        for r in remotes:
            r = r.strip()
            if r:
                sh(["git", "-C", str(work_dir), "remote", "remove", r], check=False, capture=True)
        for key in ("user.name", "user.email", "user.signingkey"):
            sh(["git", "-C", str(work_dir), "config", "--local", "--unset-all", key], check=False, capture=True)
        hooks_dir = git_dir / "hooks"
        if hooks_dir.is_dir():
            shutil.rmtree(hooks_dir)
            hooks_dir.mkdir(parents=True, exist_ok=True)

    meta = {"profile": profile_name, "source": str(src), "work": str(work_dir), "created_ts": round(time.time(), 3)}
    (ws_root / "meta.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(f"[fclaude] Prepared sanitized workspace copy (git remotes/hooks stripped): {work_dir}")
    return work_dir


def _deep_merge_profile(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge host-local private profile overrides without mutating tracked YAML files."""
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_profile(out[k], v)
        elif isinstance(v, list) and isinstance(out.get(k), list):
            merged = list(out[k])
            for item in v:
                if item not in merged:
                    merged.append(item)
            out[k] = merged
        else:
            out[k] = v
    return out


def cmd_up(args: argparse.Namespace) -> None:
    load_secrets_env()
    profile_path = Path(args.profile).resolve()
    profile = load_profile(profile_path)
    profile_name = str(profile.get("name") or profile_path.stem or "default")
    prof_state_dir = STATE_DIR / "profiles" / profile_name

    # Apply optional host-local private profile overlay (.runtime/profiles/<name>/profile.override.yaml)
    override_path = prof_state_dir / "profile.override.yaml"
    if override_path.is_file():
        profile = _deep_merge_profile(profile, load_profile(override_path))
        print(f"[fclaude] Merged local private profile override: {override_path}")

    ca_dir = STATE_DIR / "ca"
    log_dir = STATE_DIR / "logs"
    cfg_dir = STATE_DIR / "config"
    ca_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    cfg_dir.mkdir(parents=True, exist_ok=True)

    remove_container(SB_NAME)
    remove_container(GW_NAME)

    # Clear stale CA export & render effective profile for live hot-reload
    active_profile = cfg_dir / "profile.yaml"
    active_profile.write_text(yaml.safe_dump(profile, sort_keys=False, allow_unicode=True), encoding="utf-8")
    ca_file = ca_dir / "gateway-ca.crt"
    if ca_file.exists():
        ca_file.unlink()

    ensure_networks()

    region = profile.get("region") or {}
    ident = profile.get("identity") or {}
    res = profile.get("resources") or {}
    creds = profile.get("credentials") or {}
    mitmweb = profile.get("mitmweb") or {}
    workspace = profile.get("workspace") or {}

    tz = str(region.get("timezone", "America/New_York"))
    locale = str(region.get("locale", "en_US.UTF-8"))
    hostname = str(ident.get("hostname", "dev-ws-01"))
    mac = str(ident.get("mac_address", "e8:6a:64:b3:4c:21"))
    stealth_cfg = dict(profile.get("stealth") or {})
    machine_id, monotonic_uptime = _load_or_init_machine_state(prof_state_dir, ident, stealth_cfg)
    if stealth_cfg.get("enabled", False):
        stealth_cfg["uptime_offset_sec"] = monotonic_uptime

    gw_env = [
        "-e", "FCLAUDE_PROFILE_PATH=/etc/fclaude/profile.yaml",
        "-e", "FCLAUDE_CA_EXPORT_DIR=/shared/ca",
        "-e", "FCLAUDE_AUDIT_DIR=/var/log/fclaude",
    ]
    for secret_env in ("FCLAUDE_UPSTREAM_URI", "FCLAUDE_TRANSIT_URI", "FCLAUDE_DNS_SERVER", "ANTHROPIC_API_KEY"):
        val = os.environ.get(secret_env)
        if val is not None:
            gw_env.extend(["-e", secret_env])

    gw_ports: list[str] = []
    if mitmweb.get("enabled", True):
        bind_host = str(mitmweb.get("bind_host", "127.0.0.1"))
        bind_port = int(mitmweb.get("bind_port", 18082))
        gw_ports.extend(["-p", f"{bind_host}:{bind_port}:8082"])
    preview = profile.get("preview") or {}
    if preview.get("enabled", False):
        p_host = str(preview.get("bind_host", "127.0.0.1"))
        p_port = int(preview.get("bind_port", 15173))
        gw_ports.extend(["-p", f"{p_host}:{p_port}:8090"])

    gw_extra_mounts: list[str] = []
    private_addons_dir = STATE_DIR / "gateway-addons"
    if private_addons_dir.is_dir():
        gw_extra_mounts.extend(["-v", f"{private_addons_dir}:/etc/fclaude/private-addons:ro"])

    print(f"[fclaude] Creating & starting gateway ({GW_NAME})...")
    sh(
        [
            "docker",
            "create",
            "--name", GW_NAME,
            "--cap-add", "NET_ADMIN",
            "--cap-add", "NET_RAW",
            "--sysctl", "net.ipv4.ip_forward=0",
            "--cpus", str(res.get("gateway_cpus", "0.5")),
            "--memory", str(res.get("gateway_memory", "384m")),
            "--network", EGR_NET,
            *gw_ports,
            *gw_env,
            "-v", f"{active_profile}:/etc/fclaude/profile.yaml:ro",
            "-v", f"{ca_dir}:/shared/ca",
            "-v", f"{log_dir}:/var/log/fclaude",
            *gw_extra_mounts,
            GW_IMAGE,
        ]
    )

    # Copy any host-local private gateway secrets (*.secret) before start;
    # gateway entrypoint.sh enforces chown mitm:mitm & chmod 600.
    gw_secrets_dir = STATE_DIR / "gateway-secrets"
    if gw_secrets_dir.is_dir():
        for sec_file in sorted(gw_secrets_dir.glob("*.secret")):
            if sec_file.is_file() and not sec_file.is_symlink():
                sh(["docker", "cp", str(sec_file), f"{GW_NAME}:/etc/fclaude/{sec_file.name}"])

    # Attach gateway to isolated internal network BEFORE starting PID 1
    sh(["docker", "network", "connect", "--ip", GW_IP, INT_NET, GW_NAME])
    sh(["docker", "start", GW_NAME])

    # Wait for gateway preflight & public CA export
    print("[fclaude] Waiting for gateway preflight & CA export...")
    for _ in range(240):
        state = sh(["docker", "inspect", "-f", "{{.State.Running}}", GW_NAME], capture=True).stdout.strip()
        if state != "true":
            print("[fclaude] ERROR: Gateway stopped during startup. Logs:", file=sys.stderr)
            sh(["docker", "logs", GW_NAME], check=False)
            sys.exit(1)
        if ca_file.exists() and ca_file.stat().st_size > 100:
            if sh(["docker", "exec", GW_NAME, "test", "-f", "/run/fclaude/ready"],
                  capture=True, check=False).returncode == 0:
                break
        time.sleep(0.25)
    else:
        sh(["docker", "stop", "-t", "2", GW_NAME], check=False, capture=True)
        print("[fclaude] ERROR: Gateway readiness timed out. Gateway stopped.", file=sys.stderr)
        sh(["docker", "logs", GW_NAME], check=False)
        sys.exit(1)

    print("[fclaude] Gateway preflight output:")
    gw_logs = sh(["docker", "logs", GW_NAME], capture=True).stdout
    for line in gw_logs.splitlines():
        if any(tag in line for tag in ("[vless_to_xray]", "[preflight]", "[gateway]", "Web server listening")):
            print("  " + line)

    claude_dir = prof_state_dir / "claude-dir"
    claude_json = prof_state_dir / "claude.json"
    claude_dir.mkdir(parents=True, exist_ok=True)
    if not claude_json.exists():
        claude_json.write_text("{}\n", encoding="utf-8")
    os.chmod(prof_state_dir, 0o700)

    sb_mounts = [
        "-v", f"{claude_dir}:/home/dev/.claude",
        "-v", f"{claude_json}:/home/dev/.claude.json",
    ]
    if getattr(args, "workspace_copy", ""):
        work_copy = _prepare_workspace_copy(args.workspace_copy, profile_name)
        sb_mounts.extend(["-v", f"{work_copy}:/workspace/project"])
    else:
        ws_host = str(args.workspace or workspace.get("host_path") or "").strip()
        if ws_host:
            ws_ro = ":ro" if (args.read_only or workspace.get("read_only", False)) else ""
            sb_mounts.extend(["-v", f"{os.path.abspath(ws_host)}:/workspace/project{ws_ro}"])

    placeholder = str(creds.get("anthropic_placeholder", ""))

    # Use custom `runsc-stealth` runtime automatically when installed & enabled in profile
    runtime_name = "runsc"
    if stealth_cfg.get("enabled", False):
        avail_runtimes = sh(["docker", "info", "--format", "{{json .Runtimes}}"], capture=True).stdout
        if '"runsc-stealth"' in avail_runtimes:
            runtime_name = "runsc-stealth"
            stealth_json_path = cfg_dir / "stealth.json"
            stealth_json_path.write_text(json.dumps(stealth_cfg, indent=2), encoding="utf-8")
            # Sync to host /etc/fclaude/stealth.json read by runsc-stealth Sentry during early init()
            sh(["sudo", "mkdir", "-p", "/etc/fclaude"])
            sh(["sudo", "cp", str(stealth_json_path), "/etc/fclaude/stealth.json"])
            sh(["sudo", "chmod", "644", "/etc/fclaude/stealth.json"])
        else:
            print("[fclaude] Note: stealth.enabled=true but 'runsc-stealth' runtime not installed yet; using standard 'runsc'.")

    print(f"[fclaude] Creating & starting gVisor sandbox ({SB_NAME}, runtime={runtime_name})...")
    sh(
        [
            "docker",
            "create",
            "--name", SB_NAME,
            f"--runtime={runtime_name}",
            "--network", INT_NET,
            "--ip", SB_IP,
            "--mac-address", mac,
            "--hostname", hostname,
            "--dns", GW_IP,
            # NET_ADMIN is used only during PID 1 route init, then permanently cleared from bounding set
            "--cap-add", "NET_ADMIN",
            "--cpus", str(res.get("sandbox_cpus", "1.5")),
            "--memory", str(res.get("sandbox_memory", "1800m")),
            "--pids-limit", str(res.get("sandbox_pids_limit", 256)),
            "-e", f"FCLAUDE_GATEWAY_IP={GW_IP}",
            "-e", f"FCLAUDE_TZ={tz}",
            "-e", f"FCLAUDE_LOCALE={locale}",
            "-e", f"FCLAUDE_MACHINE_ID={machine_id}",
            "-e", f"FCLAUDE_ANTHROPIC_PLACEHOLDER={placeholder}",
            *sb_mounts,
            SB_IMAGE,
        ]
    )

    # Copy ONLY the public CA cert into container layer (avoids leaving a /shared/ca 9p mount)
    sh(["docker", "cp", str(ca_file), f"{SB_NAME}:/tmp/.local-root-ca.crt"])
    sh(["docker", "start", SB_NAME])

    # Wait for sandbox-init to finish CA install, resolv.conf, route setup, and cap drop
    for _ in range(60):
        sb_state = sh(["docker", "inspect", "-f", "{{.State.Running}}", SB_NAME], capture=True).stdout.strip()
        if sb_state != "true":
            print("[fclaude] ERROR: Sandbox failed to stay up. Logs:", file=sys.stderr)
            sh(["docker", "logs", SB_NAME], check=False)
            sys.exit(1)
        ready = sh(["docker", "exec", SB_NAME, "test", "-f", "/run/sandbox-ready"], check=False, capture=True)
        if ready.returncode == 0:
            break
        time.sleep(0.25)
    else:
        print("[fclaude] ERROR: Timed out waiting for sandbox readiness.", file=sys.stderr)
        sh(["docker", "logs", SB_NAME], check=False)
        sys.exit(1)

    print(f"[fclaude] UP: profile={profile.get('name')} sandbox={SB_IP} gateway={GW_IP}")
    if (profile.get("behavior_policy") or {}).get("auto_trace", False):
        _start_seccheck_trace(active_profile)
    if (profile.get("airlock") or {}).get("enabled", False):
        _start_airlock(active_profile)
    if mitmweb.get("enabled", True):
        port = int(mitmweb.get("bind_port", 18082))
        token_line = ""
        gw_logs_now = sh(["docker", "logs", GW_NAME], capture=True).stdout
        for line in gw_logs_now.splitlines():
            if "Web server listening at" in line:
                token_line = line.replace("0.0.0.0:8082", f"127.0.0.1:{port}").replace("*:8082", f"127.0.0.1:{port}")
                break
        if token_line:
            print(f"[fclaude] mitmweb: {token_line}")
        print(f"[fclaude] SSH tunnel: ssh -N -L {port}:127.0.0.1:{port} YOUR_SSH_ALIAS")
    if preview.get("enabled", False):
        p_port = int(preview.get("bind_port", 15173))
        sb_port = int(preview.get("sandbox_port", 5173))
        print(f"[fclaude] Frontend preview: sandbox:{sb_port} -> 127.0.0.1:{p_port} (ssh -N -L {sb_port}:127.0.0.1:{p_port} YOUR_SSH_ALIAS)")


def cmd_shell(args: argparse.Namespace) -> None:
    extra = list(args.cmd) if args.cmd else []
    if getattr(args, "tmux", False):
        sess = _active_airlock_cfg().get("tmux_session") or "claude"
        tmux_cmd = ["tmux", "new-session", "-A", "-s", str(sess)]
        if extra:
            tmux_cmd.extend(extra)
        exec_cmd = ["docker", "exec", "-it", SB_NAME, "/usr/local/bin/enter-dev", *tmux_cmd]
    else:
        exec_cmd = ["docker", "exec", "-it", SB_NAME, "/usr/local/bin/enter-dev", *extra]
    os.execvp("docker", exec_cmd)


def cmd_probe(args: argparse.Namespace) -> None:
    print("[fclaude] Running fingerprint & zero-leak probe inside gVisor sandbox...")
    probe_cmd = ["docker", "exec", SB_NAME, "/usr/local/bin/enter-dev", "python3", "/usr/local/lib/fclaude-probe.py"]
    expected = args.expected_country
    if args.do_assert and not expected:
        active_prof = STATE_DIR / "config" / "profile.yaml"
        if active_prof.is_file():
            expected = str(((load_profile(active_prof).get("region") or {}).get("expected_country") or ""))
    if args.do_assert:
        probe_cmd.append("--assert")
    if expected:
        probe_cmd.extend(["--expected-country", expected])
    if args.skip_egress:
        probe_cmd.append("--skip-egress")
    sh(probe_cmd)


def cmd_logs(args: argparse.Namespace) -> None:
    audit_file = STATE_DIR / "logs" / "audit.jsonl"
    if not audit_file.exists():
        print("[fclaude] No audit log found yet.")
        return
    lines = audit_file.read_text(encoding="utf-8", errors="replace").splitlines()
    filtered = []
    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if args.kind and obj.get("kind") != args.kind:
            continue
        filtered.append(obj)
    for item in filtered[-args.limit :]:
        print(json.dumps(item, ensure_ascii=False))


def cmd_status(_args: argparse.Namespace) -> None:
    sh(
        [
            "docker",
            "ps",
            "-a",
            "--filter", f"name=^/{GW_NAME}$",
            "--filter", f"name=^/{SB_NAME}$",
            "--format", "table {{.Names}}\t{{.Status}}\t{{.Ports}}",
        ]
    )


def cmd_down(_args: argparse.Namespace) -> None:
    _stop_airlock()
    _stop_seccheck_sink()
    remove_container(SB_NAME)
    remove_container(GW_NAME)
    sh(["docker", "network", "rm", INT_NET, EGR_NET], check=False, capture=True)
    print("[fclaude] Stopped and cleaned up sandbox, gateway, and networks.")


def _find_runsc_bin() -> str:
    for cand in ("/usr/local/lib/fclaude/runsc-stealth", "/usr/local/bin/runsc-stealth", "/usr/bin/runsc"):
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return "runsc"


def _stop_seccheck_sink() -> None:
    pid_file = STATE_DIR / "seccheck.pid"
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            os.kill(pid, 15)
        except Exception:
            pass
        pid_file.unlink(missing_ok=True)


def _start_seccheck_trace(profile_path: Path | None = None) -> None:
    runsc_bin = _find_runsc_bin()
    runsc_root = "/run/docker/runtime-runc/moby"
    sock_path = STATE_DIR / "seccheck.sock"
    log_path = STATE_DIR / "logs" / "behavior.jsonl"
    cfg_path = STATE_DIR / "config" / "seccheck.json"
    pid_file = STATE_DIR / "seccheck.pid"
    if profile_path is None:
        profile_path = STATE_DIR / "config" / "profile.yaml"

    cid = sh(["docker", "inspect", "-f", "{{.Id}}", SB_NAME], check=False, capture=True).stdout.strip()
    if not cid:
        print(f"[fclaude] Sandbox container '{SB_NAME}' not found.", file=sys.stderr)
        sys.exit(1)

    _stop_seccheck_sink()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    sink_cmd = [
        sys.executable,
        str(ROOT / "scripts/seccheck_sink.py"),
        "--socket", str(sock_path),
        "--log", str(log_path),
        "--container", SB_NAME,
    ]
    if profile_path.is_file():
        sink_cmd.extend(["--profile", str(profile_path)])

    sink_proc = subprocess.Popen(
        sink_cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    pid_file.write_text(str(sink_proc.pid), encoding="utf-8")
    for _ in range(30):
        if sock_path.exists():
            break
        time.sleep(0.1)

    trace_cfg = {
        "trace_session": {
            "name": "Default",
            "points": [
                {"name": "sentry/execve", "context_fields": ["time", "thread_id", "cwd", "process_name"]},
                {"name": "syscall/connect/enter", "context_fields": ["time", "thread_id", "cwd", "process_name"]},
            ],
            "sinks": [
                {"name": "remote", "config": {"endpoint": str(sock_path)}},
            ],
        }
    }
    cfg_path.write_text(json.dumps(trace_cfg, indent=2), encoding="utf-8")
    sh(["sudo", runsc_bin, f"--root={runsc_root}", "trace", "create", "--force", f"--config={cfg_path}", cid])
    print(f"[fclaude] Kernel seccheck trace & circuit-breaker active (invisible inside sandbox). Log: {log_path}")


def cmd_trace(args: argparse.Namespace) -> None:
    runsc_bin = _find_runsc_bin()
    runsc_root = "/run/docker/runtime-runc/moby"
    log_path = STATE_DIR / "logs" / "behavior.jsonl"
    pid_file = STATE_DIR / "seccheck.pid"

    if args.action == "logs":
        if not log_path.exists():
            print("[fclaude] No behavior trace log yet. Run `fclaude.py trace start` first.")
            return
        lines = [l for l in log_path.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
        if getattr(args, "violations_only", False):
            lines = [l for l in lines if '"behavior_violation"' in l]
        for l in lines[-args.limit :]:
            print(l)
        return

    cid = sh(["docker", "inspect", "-f", "{{.Id}}", SB_NAME], check=False, capture=True).stdout.strip()
    if not cid:
        print(f"[fclaude] Sandbox container '{SB_NAME}' not found.", file=sys.stderr)
        sys.exit(1)

    if args.action == "status":
        sh(["sudo", runsc_bin, f"--root={runsc_root}", "trace", "list", cid], check=False)
        alive = False
        if pid_file.exists():
            try:
                os.kill(int(pid_file.read_text().strip()), 0)
                alive = True
            except Exception:
                pass
        print(f"[fclaude] seccheck_sink_running={alive} log={log_path}")
        return

    if args.action == "stop":
        sh(["sudo", runsc_bin, f"--root={runsc_root}", "trace", "delete", "--name=Default", cid], check=False)
        _stop_seccheck_sink()
        print("[fclaude] Stopped kernel behavior trace session.")
        return

    _start_seccheck_trace()


def cmd_resume(_args: argparse.Namespace) -> None:
    sh(["docker", "unpause", SB_NAME])
    print(f"[fclaude] Unpaused {SB_NAME}.")


def cmd_active(_args: argparse.Namespace) -> None:
    from collections import Counter

    print("=== CONTAINER RESOURCES ===", flush=True)
    sh(["docker", "stats", "--no-stream", "--format", "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.NetIO}}", GW_NAME, SB_NAME], check=False)
    print("\n=== GATEWAY ACTIVE TCP SOCKETS ===", flush=True)
    sh(["docker", "exec", GW_NAME, "ss", "-tanp"], check=False)
    print("\n=== RECENT XRAY TUNNEL EXITS ===", flush=True)
    xray_log = STATE_DIR / "logs" / "xray.log"
    if xray_log.exists():
        for line in xray_log.read_text(errors="replace").splitlines()[-10:]:
            print(" ", line)
    print("\n=== AUDIT SUMMARY ===")
    audit_file = STATE_DIR / "logs" / "audit.jsonl"
    if audit_file.exists():
        kinds, actions, hosts = Counter(), Counter(), Counter()
        for raw in audit_file.read_text(errors="replace").splitlines():
            if not raw.strip():
                continue
            try:
                o = json.loads(raw)
            except Exception:
                continue
            kinds[o.get("kind")] += 1
            if o.get("action"):
                actions[o.get("action")] += 1
            h = o.get("host") or o.get("qname")
            if h:
                hosts[h] += 1
        print("  kinds:", dict(kinds))
        print("  actions:", dict(actions))
        print("  top_hosts:", hosts.most_common(10))


def cmd_mitmweb(_args: argparse.Namespace) -> None:
    logs = sh(["docker", "logs", GW_NAME], check=False, capture=True).stdout
    port = 18082
    active = STATE_DIR / "config" / "profile.yaml"
    if active.exists():
        try:
            port = int((load_profile(active).get("mitmweb") or {}).get("bind_port", 18082))
        except Exception:
            pass
    for line in reversed(logs.splitlines()):
        if "Web server listening at" in line:
            print(line.replace("0.0.0.0:8082", f"127.0.0.1:{port}").replace("*:8082", f"127.0.0.1:{port}"))
            break
    print(f"SSH tunnel: ssh -N -L {port}:127.0.0.1:{port} YOUR_SSH_ALIAS")


def cmd_test(_args: argparse.Namespace) -> None:
    sh(
        [
            "docker", "run", "--rm",
            "--entrypoint", "python3",
            "-v", f"{ROOT}:/repo:ro",
            "-w", "/repo",
            GW_IMAGE,
            "-m", "unittest", "discover", "-s", "/repo/gateway/tests", "-v",
        ]
    )


def cmd_doctor(_args: argparse.Namespace) -> None:
    print("=== fclaude doctor ===")
    runtimes = sh(["docker", "info", "--format", "{{json .Runtimes}}"], capture=True).stdout
    print("  runsc registered        :", '"runsc"' in runtimes)
    print("  runsc-stealth registered:", '"runsc-stealth"' in runtimes)
    print("  /etc/fclaude/stealth.json:", os.path.isfile("/etc/fclaude/stealth.json"))
    sec = ROOT / ".secrets.env"
    if sec.exists():
        mode = oct(sec.stat().st_mode & 0o777)
        print(f"  .secrets.env            : present (mode={mode})")
    else:
        print("  .secrets.env            : missing")
    for name in (GW_NAME, SB_NAME):
        res = sh(["docker", "inspect", "-f", "status={{.State.Status}} runtime={{.HostConfig.Runtime}} image={{.Config.Image}}", name], check=False, capture=True)
        print(f"  {name:<23}: {res.stdout.strip() or 'not created'}")


def cmd_oauth_proxy(args: argparse.Namespace) -> None:
    pid_raw = sh(["docker", "inspect", "-f", "{{.State.Pid}}", GW_NAME], check=False, capture=True).stdout.strip()
    if not pid_raw or pid_raw == "0":
        print(f"[fclaude] ERROR: Gateway container '{GW_NAME}' is not running.", file=sys.stderr)
        sys.exit(1)
    os.execvp(
        "sudo",
        [
            "sudo",
            sys.executable,
            str(ROOT / "scripts/oauth_proxy.py"),
            "--gateway-pid", pid_raw,
            "--listen-port", str(args.port),
            "--drop-uid", str(os.getuid()),
            "--drop-gid", str(os.getgid()),
        ],
    )


def cmd_diff(args: argparse.Namespace) -> None:
    active_prof = STATE_DIR / "config" / "profile.yaml"
    prof_name = args.profile_name
    if not prof_name and active_prof.is_file():
        prof_name = str(load_profile(active_prof).get("name") or "default")
    meta_file = STATE_DIR / "workspaces" / (prof_name or "default") / "meta.json"
    if not meta_file.is_file():
        print(f"[fclaude] No workspace copy metadata found at {meta_file}. Start with `up --workspace-copy <repo>`.", file=sys.stderr)
        sys.exit(1)
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    src, work = meta["source"], meta["work"]
    print(f"[fclaude] Reviewing changes between source ({src}) and sandbox copy ({work}):", flush=True)
    sh(["diff", "-ruN", "--exclude=.git", src, work], check=False)


# ---------------------------------------------------------------------------
# Host-Side Semantic Airlock (Bidirectional Translation Mirror, 0 Sandbox Footprint)
# ---------------------------------------------------------------------------

def _active_profile_data() -> tuple[str, dict[str, Any]]:
    active_prof = STATE_DIR / "config" / "profile.yaml"
    if active_prof.is_file():
        prof = load_profile(active_prof)
        return str(prof.get("name") or "default"), prof
    return "tw-res-dev", {}


def _active_airlock_cfg(profile_path: Path | None = None) -> dict[str, Any]:
    if profile_path and profile_path.is_file():
        prof = load_profile(profile_path)
    else:
        _, prof = _active_profile_data()
    cfg = dict(prof.get("airlock") or {})
    cfg.setdefault("bind_host", "127.0.0.1")
    cfg.setdefault("bind_port", 18083)
    cfg.setdefault("sandbox_language", "en-US")
    cfg.setdefault("mirror_language", "zh-CN")
    cfg.setdefault("settle_seconds", 2.0)
    cfg.setdefault("idle_flush_seconds", 8.0)
    cfg.setdefault("dispatch_jitter_sec", 0.0)
    cfg.setdefault("tmux_session", "claude")
    cfg["profile_name"] = str(prof.get("name") or "tw-res-dev")
    return cfg


def _airlock_paths() -> tuple[Path, Path, Path, Path]:
    base = STATE_DIR / "airlock"
    return base, base / "airlock.pid", base / "token", base / "mirror.jsonl"


def _airlock_pid() -> int | None:
    _, pid_file, _, _ = _airlock_paths()
    try:
        value = pid_file.read_bytes().strip()
    except FileNotFoundError:
        return None
    if not value.isdigit() or len(value) > 10 or not 1 < int(value) < 2**31:
        raise RuntimeError("Invalid Prism PID file. Refusing to signal any process.")
    return int(value)


def _matches_airlock(pid: int) -> bool:
    """Match the host process started by this checkout, not just its basename."""
    proc = Path("/proc") / str(pid)
    _, _, token_file, mirror_log = _airlock_paths()
    try:
        if proc.stat().st_uid != os.getuid() or not (proc / "exe").samefile(sys.executable):
            return False
        argv = (proc / "cmdline").read_bytes().split(b"\0")
        if argv[1] != os.fsencode(ROOT / "scripts/airlock_server.py"):
            return False
        for option, path in ((b"--token-file", token_file), (b"--mirror-log", mirror_log)):
            if argv.count(option) != 1 or argv[argv.index(option) + 1] != os.fsencode(path):
                return False
        return True
    except (OSError, IndexError):
        return False


def _airlock_alive() -> bool:
    try:
        pid = _airlock_pid()
        return pid is not None and _matches_airlock(pid)
    except (OSError, RuntimeError):
        return False


def _stop_airlock() -> None:
    pid = _airlock_pid()
    if pid is None:
        return
    if not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        raise RuntimeError("Safe Prism shutdown requires Linux pidfd support.")
    # Pin the process before inspecting /proc. A reused PID can never redirect
    # either signal to the replacement process.
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        fd = None
    if fd is not None:
        try:
            exited = select.poll()
            exited.register(fd, select.POLLIN)
            for sig, timeout_ms in ((signal.SIGTERM, 3000), (signal.SIGKILL, 1000)):
                if exited.poll(0):
                    break
                if _airlock_pid() != pid or not _matches_airlock(pid):
                    if exited.poll(0):
                        break
                    raise RuntimeError("Prism process identity mismatch. Shutdown aborted.")
                try:
                    signal.pidfd_send_signal(fd, sig)
                except ProcessLookupError:
                    break
                if exited.poll(timeout_ms):
                    break
            else:
                raise RuntimeError("Prism did not exit. Restart aborted.")
        finally:
            os.close(fd)
    if _airlock_pid() != pid:
        raise RuntimeError("Prism PID file changed during shutdown. Restart aborted.")
    _airlock_paths()[1].unlink(missing_ok=True)


def _start_airlock(profile_path: Path | None = None, mock_mode: bool = False) -> None:
    load_secrets_env()
    cfg = _active_airlock_cfg(profile_path)
    base, pid_file, token_file, mirror_log = _airlock_paths()
    base.mkdir(parents=True, exist_ok=True)
    os.chmod(base, 0o700)
    _stop_airlock()
    token_file.unlink(missing_ok=True)

    projects_dir = STATE_DIR / "profiles" / cfg["profile_name"] / "claude-dir" / "projects"
    server_log = base / "server.log"
    env = os.environ.copy()
    if mock_mode:
        env["FCLAUDE_TRANSLATE_MOCK"] = "1"

    cmd = [
        sys.executable,
        str(ROOT / "scripts/airlock_server.py"),
        "--profile-name", str(cfg["profile_name"]),
        "--projects-dir", str(projects_dir),
        "--mirror-log", str(mirror_log),
        "--token-file", str(token_file),
        "--bind-host", str(cfg["bind_host"]),
        "--bind-port", str(cfg["bind_port"]),
        "--sandbox-language", str(cfg["sandbox_language"]),
        "--mirror-language", str(cfg["mirror_language"]),
        "--settle-seconds", str(cfg["settle_seconds"]),
        "--idle-flush-seconds", str(cfg["idle_flush_seconds"]),
        "--dispatch-jitter-sec", str(cfg["dispatch_jitter_sec"]),
        "--container", SB_NAME,
        "--tmux-session", str(cfg["tmux_session"]),
    ]
    log_fd = os.open(server_log, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    os.chmod(server_log, 0o600)
    with os.fdopen(log_fd, "ab") as lf:
        proc = subprocess.Popen(cmd, stdout=lf, stderr=lf, env=env, start_new_session=True)
    pid_fd = os.open(pid_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(pid_fd, "w", encoding="utf-8") as pf:
        pf.write(str(proc.pid))

    for _ in range(40):
        if proc.poll() is not None:
            print("[fclaude] ERROR: airlock_server exited early. Log:", file=sys.stderr)
            print(server_log.read_text(encoding="utf-8", errors="replace")[-1200:], file=sys.stderr)
            sys.exit(1)
        if token_file.is_file() and token_file.read_text(encoding="utf-8").strip():
            break
        time.sleep(0.1)

    tok = token_file.read_text(encoding="utf-8").strip() if token_file.is_file() else ""
    port = int(cfg["bind_port"])
    _print_airlock_banner(str(cfg["bind_host"]), port, tok, mirror_log)


def _airlock_api_request(method: str, path: str, payload: dict[str, Any] | None = None, *, session: str | None = None) -> dict[str, Any]:
    import urllib.request

    cfg = _active_airlock_cfg()
    _, _, token_file, _ = _airlock_paths()
    tok = token_file.read_text(encoding="utf-8").strip() if token_file.is_file() else ""
    from prism_sessions import KEY, session_key
    selected = session if session is not None else session_key()
    if selected != "main":
        if not KEY.fullmatch(selected):
            raise ValueError("无效会话")
        path += ("&" if "?" in path else "?") + "session=" + selected
    url = f"http://{cfg['bind_host']}:{int(cfg['bind_port'])}{path}"
    headers = {"Authorization": f"Bearer {tok}"}
    data = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=130) as resp:
        return json.loads(resp.read().decode("utf-8"))


def cmd_airlock(args: argparse.Namespace) -> None:
    cfg = _active_airlock_cfg()
    _, _, token_file, mirror_log = _airlock_paths()
    port = int(cfg["bind_port"])

    if args.action == "start":
        _start_airlock(mock_mode=getattr(args, "mock", False))
        return
    if args.action == "stop":
        _stop_airlock()
        print("[fclaude] Stopped Semantic Airlock server.")
        return
    if args.action == "url":
        if not _airlock_alive() or not token_file.is_file():
            print("[fclaude] Airlock is not running. Start with `python3 scripts/fclaude.py airlock start`.")
            return
        tok = token_file.read_text(encoding="utf-8").strip()
        print(f"http://{cfg['bind_host']}:{port}/?token={tok}")
        print(f"SSH tunnel: ssh -N -L {port}:127.0.0.1:{port} YOUR_SSH_ALIAS")
        return
    if args.action == "status":
        alive = _airlock_alive()
        print(f"[fclaude] airlock_running={alive} mirror_log={mirror_log}")
        if alive:
            try:
                print(json.dumps(_airlock_api_request("GET", "/api/status"), indent=2, ensure_ascii=False))
            except Exception as exc:
                print(f"[fclaude] status query error: {exc}")
        return


def _use_color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _c(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _use_color() else text


def _print_airlock_banner(bind_host: str, port: int, tok: str, mirror_log: Path) -> None:
    url = f"http://{bind_host}:{port}/?token={tok}"
    tunnel = f"ssh -N -L {port}:127.0.0.1:{port} YOUR_SSH_ALIAS"
    print(_c("┌─ Prism Console · 棱镜控制台 ──────────────────────────────────────────", "36;1"))
    print(f"│ {_c('Web 控制台', '32;1')} : {url}")
    print(f"│ {_c('SSH 隧道  ', '33;1')} : {tunnel}")
    print(f"│ {_c('镜像日志  ', '90')} : {mirror_log}")
    print(f"│ {_c('终端交互  ', '90')} : python3 scripts/fclaude.py say   |   python3 scripts/fclaude.py mirror -f")
    print(_c("└────────────────────────────────────────────────────────────────────────", "36;1"))


def _format_mirror_entry(obj: dict[str, Any], raw: bool = False) -> str:
    if raw:
        return json.dumps(obj, ensure_ascii=False)
    ts = time.strftime("%H:%M:%S", time.localtime(float(obj.get("ts") or time.time())))
    if obj.get("kind") == "user_inbound":
        tag = _c("命令直通", "33;1") if obj.get("passthrough") else _c(f"入站 → {obj.get('target_lang')}", "36;1")
        return (
            f"\n{_c('───', '90')} [{_c(ts, '90')}] {tag} {_c('───', '90')}\n"
            f"{_c('原文:', '90')} {obj.get('original_text', '')}\n"
            f"{_c('沙箱:', '36')} {obj.get('translated_text', '')}"
        )
    skipped = int(obj.get("tool_steps_skipped") or 0)
    lat = obj.get("latency_sec", "?")
    tlang = obj.get("target_lang", "")
    err = obj.get("error", "")
    meta = f"已跳过 {skipped} 步 Bash/工具 · {lat}s"
    title = _c(f"模型最终回复 → {tlang}", "32;1")
    hdr = f"\n{_c('═══', '32')} [{_c(ts, '90')}] {title} ({_c(meta, '90')}) {_c('═══', '32')}"
    if obj.get("status") != "ok":
        err_line = _c(f"[翻译异常: {err}]", "31")
        return f"{hdr}\n{err_line}\n{obj.get('original_text', '')}"
    return f"{hdr}\n{obj.get('translated_text', '')}"


def cmd_mirror(args: argparse.Namespace) -> None:
    from prism_sessions import session_dir
    _, _, _, mirror_log = _airlock_paths()
    mirror_log = session_dir(mirror_log.parent) / mirror_log.name
    if not mirror_log.is_file() and not args.follow:
        print("[fclaude] No mirror entries yet. Start airlock with `python3 scripts/fclaude.py airlock start`.")
        return

    formatter = _format_mirror_entry
    if getattr(args, "both", False):
        from studio_terminal import format_turn
        formatter = format_turn

    def _matches(obj: dict[str, Any]) -> bool:
        return args.all or getattr(args, "both", False) or obj.get("kind") == "model_final"

    printed_offset = 0
    if mirror_log.is_file():
        raw_bytes = mirror_log.read_bytes()
        printed_offset = len(raw_bytes)
        items = []
        for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except Exception:
                continue
            if _matches(obj):
                items.append(obj)
        for obj in items[-args.limit :]:
            print(formatter(obj, raw=args.raw), flush=True)

    if not args.follow:
        return
    if not getattr(args, "both", False):
        print("[fclaude] Following translated final model outputs (Ctrl+C to stop)...", flush=True)
    try:
        while True:
            if mirror_log.is_file():
                size = mirror_log.stat().st_size
                if size < printed_offset:
                    printed_offset = 0
                if size > printed_offset:
                    with open(mirror_log, "rb") as f:
                        f.seek(printed_offset)
                        chunk = f.read()
                    last_nl = chunk.rfind(b"\n")
                    if last_nl >= 0:
                        printed_offset += last_nl + 1
                        for line in chunk[: last_nl + 1].decode("utf-8", errors="replace").splitlines():
                            if not line.strip():
                                continue
                            try:
                                obj = json.loads(line)
                            except Exception:
                                continue
                            if _matches(obj):
                                print(formatter(obj, raw=args.raw), flush=True)
            time.sleep(0.5)
    except KeyboardInterrupt:
        return


def cmd_studio(args: argparse.Namespace) -> None:
    from studio_terminal import launch
    launch()


def cmd_ui(args: argparse.Namespace) -> None:
    """Start (or reuse) Prism Console and print clickable URL & SSH tunnel."""
    cfg = _active_airlock_cfg()
    _, _, token_file, mirror_log = _airlock_paths()
    if _airlock_alive() and token_file.is_file() and not getattr(args, "mock", False):
        tok = token_file.read_text(encoding="utf-8").strip()
        _print_airlock_banner(str(cfg["bind_host"]), int(cfg["bind_port"]), tok, mirror_log)
        return
    _start_airlock(mock_mode=getattr(args, "mock", False))


def _dispatch_one_say(
    text: str,
    sb_lang: str,
    mode: str,
    preview: bool,
    mock: bool,
    cfg: dict[str, Any],
) -> None:
    if _airlock_alive() and not mock:
        if preview:
            res = _airlock_api_request("POST", "/api/translate", {"text": text, "sandbox_language": sb_lang})
            tag = _c("命令直通", "33;1") if res.get("passthrough") else _c(f"译文预览 ({sb_lang}, {res.get('latency_sec', 0)}s)", "36;1")
            print(f"{tag}:\n{res.get('translated_text', '')}")
        else:
            res = _airlock_api_request(
                "POST",
                "/api/send",
                {"text": text, "mode": mode, "sandbox_language": sb_lang},
            )
            tag = _c("命令直通", "33;1") if res.get("passthrough") else _c(f"已投递 ({res.get('target_lang')}, {mode})", "32;1")
            print(f"{tag}:\n{res.get('translated_text', '')}")
        return

    sys.path.insert(0, str(ROOT / "scripts"))
    from airlock_core import MirrorStore, OpenAICompatTranslator, is_passthrough_input
    from airlock_server import SandboxDispatcher

    translator = OpenAICompatTranslator.from_env({"mock_mode": True} if mock else None)
    passthrough = is_passthrough_input(text)
    t0 = time.monotonic()
    translated = text if passthrough else translator.translate(text, target_lang=sb_lang, direction="to_sandbox")
    latency = round(time.monotonic() - t0, 2)

    if preview or mode == "preview_only":
        print(translated)
        return

    dispatcher = SandboxDispatcher(container=SB_NAME, tmux_session=str(cfg["tmux_session"]))
    if mode == "tmux":
        dispatch_res = dispatcher.send_tmux(translated, submit=True)
    else:
        dispatch_res = dispatcher.send_headless_async(translated)

    _, _, _, mirror_log = _airlock_paths()
    MirrorStore(mirror_log).append(
        {
            "id": secrets.token_hex(6),
            "kind": "user_inbound",
            "passthrough": passthrough,
            "source_lang": str(cfg["mirror_language"]),
            "target_lang": sb_lang,
            "original_text": text,
            "translated_text": translated,
            "dispatch": dispatch_res,
            "latency_sec": latency,
        }
    )
    tag = _c("命令直通", "33;1") if passthrough else _c(f"已投递 ({sb_lang}, {mode}, {latency}s)", "32;1")
    print(f"{tag}:\n{translated}")


def _say_interactive_repl(args: argparse.Namespace, cfg: dict[str, Any]) -> None:
    sb_lang = args.lang or str(cfg["sandbox_language"])
    mr_lang = str(cfg["mirror_language"])
    mode = args.mode
    print(_c("┌─ Prism Terminal · 棱镜终端（支持中文直发 · /cmd 与 y/n 原样直通）──────", "36;1"))
    print("│ 内置指令（以冒号开头，避免与 Claude /compact 等斜杠命令冲突）:")
    print("│   :preview <文本>   仅翻译预览不发送    | :screen        查看沙箱 tmux 实时画面")
    print("│   :key <y|n|Esc>    直通按键给沙箱 TUI  | :mirror [N]    查看最新 N 条翻译镜像")
    print("│   :lang <沙箱> <镜像> 切换语言组合      | :ping          测试翻译 API 连通性")
    print("│   :quit / Ctrl+D    退出交互台")
    print(_c("└────────────────────────────────────────────────────────────────────────", "36;1"))
    while True:
        try:
            prompt_str = _c(f"airlock [{mr_lang} → {sb_lang} | {mode}]", "36;1") + " > "
            line = input(prompt_str).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not line:
            continue
        if line in (":q", ":quit", ":exit"):
            return
        if line == ":help":
            print("指令: :preview <文本> | :screen | :mirror [N] | :key <y|n|1|2|Enter|Escape|C-c> | :lang <en-US> <zh-CN> | :ping | :quit")
            continue
        try:
            if line.startswith(":preview "):
                _dispatch_one_say(line[len(":preview "):].strip(), sb_lang, mode, True, args.mock, cfg)
            elif line.startswith(":key "):
                key = line[len(":key "):].strip()
                if _airlock_alive():
                    _airlock_api_request("POST", "/api/raw-key", {"key": key})
                else:
                    sys.path.insert(0, str(ROOT / "scripts"))
                    from airlock_server import SandboxDispatcher
                    SandboxDispatcher(container=SB_NAME, tmux_session=str(cfg["tmux_session"])).send_raw_key(key)
                print(_c(f"已直通按键: {key}", "32"))
            elif line == ":screen":
                sys.path.insert(0, str(ROOT / "scripts"))
                from airlock_server import SandboxDispatcher
                scr = SandboxDispatcher(container=SB_NAME, tmux_session=str(cfg["tmux_session"])).capture_tmux_screen(40)
                if not scr["attached"]:
                    print(_c("沙箱 tmux 未启动，可执行 `python3 scripts/fclaude.py shell --tmux`。", "33"))
                else:
                    print(_c("─── 沙箱 tmux 画面 ───", "90"))
                    print(scr["screen"])
                    if scr["needs_attention"]:
                        print(_c(f"⚠ 检测到等待确认提示: {scr['attention_hint']}（可用 :key y 放行）", "33;1"))
            elif line.startswith(":mirror"):
                parts = line.split()
                n = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 3
                cmd_mirror(argparse.Namespace(limit=n, follow=False, all=False, raw=False))
            elif line.startswith(":lang "):
                parts = line.split()
                if len(parts) >= 2:
                    sb_lang = parts[1]
                if len(parts) >= 3:
                    mr_lang = parts[2]
                if _airlock_alive():
                    _airlock_api_request("POST", "/api/config", {"sandbox_language": sb_lang, "mirror_language": mr_lang})
                print(_c(f"已切换语言: 沙箱 {sb_lang} ⇄ 镜像 {mr_lang}", "32"))
            elif line == ":ping":
                if _airlock_alive():
                    r = _airlock_api_request("POST", "/api/test-translator", {})
                    print(_c(f"连通正常 ({r['model']}, {r['latency_sec']}s): {r['sample_out']}", "32"))
                else:
                    sys.path.insert(0, str(ROOT / "scripts"))
                    from airlock_core import OpenAICompatTranslator
                    tr = OpenAICompatTranslator.from_env({"mock_mode": True} if args.mock else None)
                    print(_c("连通正常: " + tr.translate("Prove $e^{i\\pi}+1=0$.", mr_lang, "to_mirror"), "32"))
            else:
                _dispatch_one_say(line, sb_lang, mode, args.preview, args.mock, cfg)
        except Exception as exc:
            print(_c(f"错误: {exc}", "31"), file=sys.stderr)


def cmd_say(args: argparse.Namespace) -> None:
    load_secrets_env()
    cfg = _active_airlock_cfg()
    text = " ".join(args.prompt).strip()
    if not text:
        if sys.stdin.isatty():
            _say_interactive_repl(args, cfg)
            return
        text = sys.stdin.read().strip()
    if not text:
        print("[fclaude] Empty prompt.", file=sys.stderr)
        sys.exit(2)

    sb_lang = args.lang or str(cfg["sandbox_language"])
    _dispatch_one_say(text, sb_lang, args.mode, args.preview, args.mock, cfg)


def main() -> None:
    parser = argparse.ArgumentParser(prog="fclaude", description="Prism Sandbox · 棱镜沙箱 | gVisor and MITM gateway CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_build = sub.add_parser("build", help="Build gateway and sandbox Docker images")
    p_build.add_argument("--no-cache", action="store_true")
    p_build.set_defaults(func=cmd_build)

    p_up = sub.add_parser("up", help="Start gateway and gVisor sandbox from a profile")
    p_up.add_argument("--profile", default=str(ROOT / "profiles/us-east-dev.yaml"))
    p_up.add_argument("--workspace", default="", help="Optional host project path mounted to /workspace/project")
    p_up.add_argument("--workspace-copy", default="", help="Copy repo into isolated workspace stripping git remotes (`rh`) & hooks")
    p_up.add_argument("--read-only", action="store_true", help="Mount workspace read-only (for code review)")
    p_up.set_defaults(func=cmd_up)

    p_shell = sub.add_parser("shell", help="Open a clean zero-cap shell inside the gVisor sandbox")
    p_shell.add_argument("--tmux", action="store_true", help="Attach/create persistent tmux session for Semantic Airlock bridge")
    p_shell.add_argument("cmd", nargs=argparse.REMAINDER, help="Optional command to execute")
    p_shell.set_defaults(func=cmd_shell)

    p_probe = sub.add_parser("probe", help="Run inside-sandbox fingerprint & leak verification suite")
    p_probe.add_argument("--assert", dest="do_assert", action="store_true", help="Fail non-zero on any fingerprint/isolation violation")
    p_probe.add_argument("--expected-country", default="", help="Override expected GeoIP country code")
    p_probe.add_argument("--skip-egress", action="store_true", help="Skip live HTTPS egress check")
    p_probe.set_defaults(func=cmd_probe)

    p_logs = sub.add_parser("logs", help="View structured gateway JSONL audit logs")
    p_logs.add_argument("--kind", choices=["dns", "http", "http_error", "telemetry", "policy_block"], default=None)
    p_logs.add_argument("-n", "--limit", type=int, default=30)
    p_logs.set_defaults(func=cmd_logs)

    p_status = sub.add_parser("status", help="Show container status")
    p_status.set_defaults(func=cmd_status)

    p_down = sub.add_parser("down", help="Stop and remove sandbox, gateway, and isolated networks")
    p_down.set_defaults(func=cmd_down)

    p_trace = sub.add_parser("trace", help="Manage invisible kernel-level gVisor seccheck behavior auditing")
    p_trace.add_argument("action", choices=["start", "stop", "status", "logs"])
    p_trace.add_argument("-n", "--limit", type=int, default=30)
    p_trace.add_argument("--violations-only", action="store_true", help="Filter behavior logs to violations only")
    p_trace.set_defaults(func=cmd_trace)

    p_resume = sub.add_parser("resume", help="Unpause sandbox after a behavior_policy pause circuit-breaker")
    p_resume.set_defaults(func=cmd_resume)

    p_active = sub.add_parser("active", help="Inspect live active connections, xray exits, and audit summary")
    p_active.set_defaults(func=cmd_active)

    p_mitmweb = sub.add_parser("mitmweb", help="Print live mitmweb URL/token and SSH tunnel command")
    p_mitmweb.set_defaults(func=cmd_mitmweb)

    p_test = sub.add_parser("test", help="Run gateway privacy and startup unit tests inside gateway image")
    p_test.set_defaults(func=cmd_test)

    p_doctor = sub.add_parser("doctor", help="Check runtime health, stealth config, and secrets hygiene")
    p_doctor.set_defaults(func=cmd_doctor)

    p_oauth = sub.add_parser("oauth-proxy", help="Temporary 127.0.0.1 SOCKS5 bridge sharing gateway's exact residential exit for browser OAuth")
    p_oauth.add_argument("--port", type=int, default=10809)
    p_oauth.set_defaults(func=cmd_oauth_proxy)

    p_diff = sub.add_parser("diff", help="Review diff between original repo and isolated --workspace-copy")
    p_diff.add_argument("--profile-name", default="")
    p_diff.set_defaults(func=cmd_diff)

    p_air = sub.add_parser("airlock", help="Manage Prism Mirror and Prism Console (127.0.0.1:18083)")
    p_air.add_argument("action", choices=["start", "stop", "status", "url"])
    p_air.add_argument("--mock", action="store_true", help="Use offline mock translator for UI/pipeline smoke tests")
    p_air.set_defaults(func=cmd_airlock)

    p_ui = sub.add_parser("ui", help="Start or reuse Prism Console (127.0.0.1:18083) and show URL")
    p_ui.add_argument("--mock", action="store_true", help="Start with offline mock translator")
    p_ui.set_defaults(func=cmd_ui)

    p_studio = sub.add_parser("studio", help="Open Prism Terminal with Claude Code and a bilingual mirror")
    p_studio.set_defaults(func=cmd_studio)

    p_mir = sub.add_parser("mirror", help="Stream translated replies in Prism Mirror (skips bash/tool steps)")
    p_mir.add_argument("-n", "--limit", type=int, default=20)
    p_mir.add_argument("-f", "--follow", action="store_true", help="Follow new translated final outputs in real time")
    p_mir.add_argument("--all", action="store_true", help="Include inbound user prompts alongside model final outputs")
    p_mir.add_argument("--both", action="store_true", help="Show both languages of prompts and final answers")
    p_mir.add_argument("--raw", action="store_true", help="Output raw JSONL records")
    p_mir.set_defaults(func=cmd_mirror)

    p_say = sub.add_parser("say", help="Translate prompt into sandbox target language and inject into sandbox")
    p_say.add_argument("--preview", action="store_true", help="Print translation only without sending into sandbox")
    p_say.add_argument("--mode", choices=["tmux", "headless", "preview_only"], default="tmux")
    p_say.add_argument("--lang", default="", help="Override sandbox target language (default from profile.yaml)")
    p_say.add_argument("--mock", action="store_true", help="Use offline mock translator")
    p_say.add_argument("prompt", nargs="*", help="Prompt text in any language (or pass via stdin)")
    p_say.set_defaults(func=cmd_say)

    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
