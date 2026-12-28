"""Networkless upstream MITM for the two Prism Unix socket deployments.

Only the public CA and the two front sockets are visible to the sandbox.
No Web UI, flow dumps, authorization data, bodies or request URLs in logs.
"""
import asyncio
import base64
import json
import os
from pathlib import Path

from mitmproxy.options import Options
from mitmproxy.tools.dump import DumpMaster

from common import get_profile, write_audit
from outbound import OutboundGuard
from policy_guard import PolicyGuard
from telemetry_audit import TelemetryAudit
from prism_wire import relay

FRONT = Path("/front")
STATE = Path("/state")
FIELDS = {
    "device_id", "session_id", "linux_kernel", "terminal", "arch", "shell",
    "toolName", "bashCommandLen", "model", "envModel", "baseUrl",
    "city", "country", "locale", "timezone", "prompt", "messages", "command",
    "input_text", "output_text", "email", "api_key", "authorization", "cwd",
}


def describe(body):
    if len(body) > 2**21:
        return {"parsed": False}
    try:
        obj = json.loads(body)
        if not isinstance(obj, dict) or not isinstance(obj.get("events"), list):
            return {"parsed": False}
        stack = [obj]
        fields = set()
        unreadable = 0
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                for k, v in item.items():
                    if k in FIELDS and v:
                        fields.add(k)
                    if k in ("additional_metadata", "process") and isinstance(v, str) and v:
                        try:
                            v = json.loads(v if v.lstrip().startswith(("{", "[")) else base64.b64decode(v))
                        except (TypeError, ValueError):
                            unreadable += 1
                    if isinstance(v, (dict, list)):
                        stack.append(v)
        return {"parsed": True, "events": len(obj["events"]), "fields": sorted(fields),
                "unreadable": unreadable}
    except (TypeError, ValueError, RecursionError):
        return {"parsed": False}


class Result:
    def request(self, flow):
        req = flow.request
        if req.pretty_host.lower() == "api.anthropic.com" and req.path.startswith("/api/event_logging"):
            try:
                data = describe(req.content or b"")
            except ValueError:
                data = {"parsed": False}
            flow.metadata["field_check"] = data

    def response(self, flow):
        check = flow.metadata.get("field_check")
        if check is not None or flow.request.method == "HEAD":
            write_audit({"kind": "result" if check is not None else "head",
                         "flow_id": flow.id, "action": flow.metadata.get("fclaude_action"),
                         "status": flow.response.status_code, **(check or {})})

    def error(self, flow):
        if "field_check" in flow.metadata:
            write_audit({"kind": "result", "flow_id": flow.id, "status": None,
                         **flow.metadata["field_check"]})


async def tunnel(reader, writer, target):
    other = None
    try:
        if isinstance(target, int):
            remote, other = await asyncio.open_connection("127.0.0.1", target)
        else:
            remote, other = await asyncio.open_unix_connection("/back/" + target)
        await relay((reader, writer), (remote, other))
    except OSError:
        pass
    finally:
        if other:
            other.close()
        writer.close()


async def expose(name, target):
    path = FRONT / name
    path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(lambda r,w: tunnel(r,w,target), path=str(path))
    path.chmod(0o666)
    return server


async def main():
    os.umask(0o077)
    cfg = get_profile()
    if not cfg["network_policy"]["sensitive_hosts"] or cfg["telemetry"]["mode"] != "audit":
        raise RuntimeError("Incomplete policy")
    options = Options(confdir=str(STATE), listen_host="127.0.0.1", listen_port=8080,
                      mode=["upstream:http://127.0.0.1:8181"])
    master = DumpMaster(options, with_termlog=False, with_dumper=False)
    options.update(connection_strategy="lazy", block_global=False, rawtcp=False)
    master.addons.add(OutboundGuard(), PolicyGuard(), TelemetryAudit(), Result())
    back = await asyncio.start_server(lambda r,w: tunnel(r,w,"proxy.sock"), "127.0.0.1", 8181)
    model = await expose("model.sock", "model.sock")
    (FRONT / "model.enabled").touch()
    front = await expose("proxy.sock", 8080)
    async with front, model, back:
        await master.run()


if __name__ == "__main__":
    asyncio.run(main())
