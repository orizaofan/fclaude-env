"""Supervise gVisor seccheck for this deployment only. Log categories, never argv."""
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

LIB = Path(__file__).resolve().parent
sys.path.insert(0, str(LIB))
import seccheck_sink as sink

STATE = Path("/var/lib/prism-behavior")
SOCK = STATE / "events.sock"
CONFIG = STATE / "trace.json"
BOX = "fclaude-sandbox"
RUNSC = "/usr/local/lib/prism-gvisor-20261226.0/runsc"
append = sink._append_jsonl


def minimal(path, obj, limit, lock):
    data = {k: obj[k] for k in ("ts", "kind", "dropped", "action") if k in obj}
    if obj.get("reason"):
        data["reason"] = obj["reason"].split(":")[0]
    append(path, data, limit, lock)


def inspect():
    fmt = '{{.Id}} {{.State.StartedAt}} {{.State.Running}} {{.HostConfig.Runtime}} {{index .Config.Labels "prism.audit"}}'
    values = subprocess.check_output(
        ["/usr/bin/docker", "inspect", "-f", fmt, BOX], timeout=8,
        text=True, stderr=subprocess.DEVNULL).split()
    if values[2:] != ["true", "prism-runsc", "1"]:
        raise ValueError("not the audited sandbox")
    return values[:2]


def attach():
    try:
        for _ in range(50):
            if SOCK.is_socket():
                break
            time.sleep(.1)
        else:
            raise RuntimeError("trace socket unavailable")
        cid, started = inspect()
        config = {"trace_session": {"name": "Default", "points": [
            {"name": name, "context_fields": ["time", "thread_id"]}
            for name in ("sentry/execve", "syscall/connect/enter")
        ], "sinks": [{"name": "remote", "config": {"endpoint": str(SOCK)}}]}}
        CONFIG.write_text(json.dumps(config))
        subprocess.run([RUNSC, "--root=/run/docker/runtime-runc/moby", "trace",
                        "create", "--force", "--config=" + str(CONFIG), cid],
                       timeout=16, check=True)
        while True:
            time.sleep(15)
            if inspect() != [cid, started]:
                break
    finally:
        os._exit(1)


if __name__ == "__main__":
    os.umask(0o077)
    SOCK.unlink(missing_ok=True)
    sink._append_jsonl = minimal
    guard = sink.BehaviorGuard(container_name=inspect()[0])
    guard._policy = json.loads((LIB / "behavior.json").read_text())
    threading.Thread(target=attach, daemon=True).start()
    sink.serve(SOCK, STATE / "behavior.jsonl", guard)
