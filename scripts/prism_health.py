"""Prism diagnostics. Only fixed status codes leave this process."""

import base64
import http.client
import json
import secrets
import struct
import subprocess
import sys
import zlib

ERRORS = (
    OSError,
    ValueError,
    RuntimeError,
    KeyError,
    TypeError,
    AttributeError,
    subprocess.SubprocessError,
    http.client.HTTPException,
    IndexError,
)
RUNTIMES = {
    "runc": "runc · 容器",
    "prism-runsc": "gVisor · 独立内核",
    "runsc": "gVisor · 独立内核",
    "runsc-stealth": "runsc-stealth",
}
LABELS = {
    "service": "控制台",
    "isolation": "断网保护",
    "proxy": "代理 HTTPS",
    "model": "Astra 对话",
    "image": "截图识别",
    "translation": "翻译",
}
STATES = {
    "ok": "通过",
    "failed": "失败",
    "missing": "未配置",
    "skip": "未测试",
    "offline": "已断网",
    "configured": "已配置",
}
CONTAINER = "fclaude-sandbox"
# Use the sandbox's own local authorization and listener. Never return credentials.
CLIENT = """
import json,http.client,pathlib,sys
settings=pathlib.Path.home()/'.claude/settings.json'
if not settings.exists():
    sys.exit(3)
env=json.loads(settings.read_text()).get('env',{})
if env.get('ANTHROPIC_BASE_URL','').rstrip('/')!='http://127.0.0.1:17892' or env.get('ANTHROPIC_MODEL')!='gpt-6.3-astra':
    sys.exit(3)
payload=sys.stdin.buffer.read()
conn=http.client.HTTPConnection('127.0.0.1',17892,timeout=145)
conn.request('POST' if payload else 'GET','/v1/messages' if payload else '/v1/models',
             payload,{'Authorization':'Bearer '+env['ANTHROPIC_AUTH_TOKEN'],'Content-Type':'application/json'})
r=conn.getresponse()
if r.status!=200:sys.exit(1)
obj=json.load(r)
if not payload:
    sys.exit(0 if any(x['id']=='gpt-6.3-astra' for x in obj['data']) else 1)
if obj.get('model')!='gpt-6.3-astra':sys.exit(1)
print(''.join(x['text'] for x in obj['content'] if x['type']=='text')[:128])
"""


def challenge():
    # Four random colour tiles. No text, filenames or metadata encode the answer.
    colors = {"R": b"\xff\0\0", "G": b"\0\xff\0", "B": b"\0\0\xff", "Y": b"\xff\xff\0"}
    expected = "".join(secrets.choice(list(colors)) for _ in range(4))
    row = b"\0" + b"\xff\xff\xff".join(colors[k] * 96 for k in expected)

    def chunk(kind, data):
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data))
        )

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", 387, 96, 8, 2, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(row * 96))
        + chunk(b"IEND", b"")
    )
    return expected, base64.b64encode(png).decode()


def client(content=None):
    payload = (
        b""
        if content is None
        else json.dumps(
            {
                "model": "gpt-6.3-astra",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": content}],
            }
        ).encode()
    )
    p = subprocess.run(
        ["docker", "exec", "-i", CONTAINER, "python3", "-IB", "-c", CLIENT],
        input=payload,
        capture_output=True,
        check=False,
        timeout=150 if payload else 6,
    )
    if p.returncode == 3:
        return "missing"
    if p.returncode:
        raise RuntimeError()
    return "configured" if not payload else p.stdout.decode().strip()


def isolation():
    mode = subprocess.check_output(
        ["docker", "inspect", "--format", "{{.HostConfig.NetworkMode}}", CONTAINER],
        timeout=5,
    ).strip()
    return (
        mode == b"none"
        and subprocess.check_output(
            [
                "docker",
                "exec",
                CONTAINER,
                "/usr/bin/python3",
                "-IB",
                "/opt/prism_wire.py",
                "isolation",
            ],
            timeout=10,
        ).strip()
        == b"isolated"
    )


def gateway_isolation():
    def inspect(*args):
        return subprocess.check_output(["docker", *args], timeout=8).strip()

    ids = json.loads(
        inspect("inspect", "-f", "{{json .NetworkSettings.Networks}}", CONTAINER)
    )
    if len(ids) != 1:
        return False
    network = next(iter(ids.values()))["NetworkID"]
    if not network:
        return False
    data = json.loads(inspect("network", "inspect", network))[0]
    return data["Internal"] is True and {
        v["Name"] for v in data["Containers"].values()
    } == {CONTAINER, "fclaude-gateway"}


def gateway_proxy():
    # Readiness alone may be stale. Check HTTPS from the sandbox too.
    subprocess.run(
        ["docker", "exec", "fclaude-gateway", "test", "-f", "/run/fclaude/ready"],
        timeout=6,
        check=True,
        capture_output=True,
    )
    code = """import http.client
c=http.client.HTTPSConnection('api.anthropic.com',timeout=12)
c.request('HEAD','/')
raise SystemExit(0 if c.getresponse().status in (200, 404, 405) else 1)"""
    subprocess.run(
        [
            "docker",
            "exec",
            CONTAINER,
            "/usr/local/bin/enter-dev",
            "python3",
            "-IB",
            "-c",
            code,
        ],
        timeout=16,
        check=True,
        capture_output=True,
    )
    return "passed"


def gateway_ready():
    try:
        return gateway_isolation() and gateway_proxy() == "passed"
    except ERRORS:
        return False


def gateway_client(content=None):
    # Use the installed CLI with its own configured transport. No tools or shared session.
    if content is None:
        return "configured"
    message = {"type": "user", "message": {"role": "user", "content": content}}
    output = subprocess.check_output(
        [
            "docker",
            "exec",
            "-i",
            CONTAINER,
            "/usr/local/bin/enter-dev",
            "claude",
            "-p",
            "--model",
            "gpt-6.3-astra",
            "--tools",
            "",
            "--disable-slash-commands",
            "--no-session-persistence",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
        ],
        input=(json.dumps(message) + "\n").encode(),
        stderr=subprocess.DEVNULL,
        timeout=150,
    )
    reply = json.loads(output.splitlines()[-1])
    if (
        reply.get("type") != "result"
        or reply.get("is_error")
        or "gpt-6.3-astra" not in reply.get("modelUsage", {})
    ):
        raise RuntimeError()
    return reply["result"].strip()


def diagnose(api, live=True, *, gateway=False):
    result = dict.fromkeys(LABELS, "skip")
    status = api("GET", "/api/status")
    result["runtime"] = status.get("sandbox_runtime")
    model_client = gateway_client if gateway else client
    profile_ok = (
        (
            status.get("profile") != "prism-standard"
            and result["runtime"] == "runsc-stealth"
        )
        if gateway
        else status.get("profile") == "prism-standard"
    )
    ok = profile_ok and status["sandbox_running"] and not status["sandbox_paused"]
    result["service"] = "ok" if ok else "failed"
    if not ok:
        return result
    result["isolation"] = "failed"
    try:
        if not (gateway_isolation() if gateway else isolation()):
            return result
        result["isolation"] = "ok"
        state = (
            gateway_proxy() if gateway else api("POST", "/api/network", {})["network"]
        )
    except ERRORS:
        return result
    result["proxy"] = {"passed": "ok", "missing": "offline"}.get(state, "failed")
    if result["proxy"] != "ok":
        return result
    try:
        result["model"] = model_client()
        if live and result["model"] == "configured":
            code = secrets.token_hex(4)
            result["model"] = (
                "ok" if model_client("Reply only with " + code) == code else "failed"
            )
    except ERRORS:
        result["model"] = "failed"
    if result["model"] == "ok":
        result["image"] = "failed"
        try:
            answer, png = challenge()
            got = model_client(
                [
                    {
                        "type": "image",
                        "source": {
                            "type": "base64",
                            "media_type": "image/png",
                            "data": png,
                        },
                    },
                    {
                        "type": "text",
                        "text": "Read the four tiles left to right. R red, G green, B blue, Y yellow. Repeats possible. Reply with exactly four letters.",
                    },
                ]
            )
            if got.upper() == answer:
                result["image"] = "ok"
        except ERRORS:
            result["image"] = "failed"
    result["translation"] = "missing"
    if status.get("translator_configured") and status.get("translator_model") != "mock":
        result["translation"] = "configured"
        if live:
            result["translation"] = "failed"
            try:
                tr = api(
                    "POST",
                    "/api/translate",
                    {"text": "一只蓝色的猫", "sandbox_language": "en-US"},
                )
                value = tr["translated_text"].lower()
                if not tr.get("passthrough") and "blue" in value and "cat" in value:
                    result["translation"] = "ok"
            except ERRORS:
                result["translation"] = "failed"
    return result


def summary(result):
    if set(result) != set(LABELS) | {"runtime"}:
        raise ValueError("验收结果不完整")
    items = [RUNTIMES.get(result["runtime"], "未知运行时")]
    for key, label in LABELS.items():
        items.append(label + "  " + STATES[result[key]])
    return items


def acceptance(result):
    if (
        result["service"] != "ok"
        or result["isolation"] != "ok"
        or result["runtime"] not in tuple(RUNTIMES)
    ):
        return "failed"
    if result["proxy"] == "offline":
        return "offline"
    if result["proxy"] != "ok" or "failed" in result.values():
        return "failed"
    if result["model"] == "missing" or result["translation"] == "missing":
        return "partial"
    return "complete" if all(result[k] == "ok" for k in LABELS) else "failed"


if __name__ == "__main__":
    from fclaude import _airlock_api_request

    report = diagnose(_airlock_api_request, gateway=sys.argv[1:] == ["gateway"])
    if sys.argv[1:] in (["gateway"], ["live"]):
        from prism_fleet import audit

        audit(sys.argv[1], acceptance(report) == "complete")
    print(acceptance(report) if sys.argv[1:] == ["acceptance"] else json.dumps(report))
