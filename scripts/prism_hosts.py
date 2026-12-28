"""Mac-local Prism server inventory. Only explicitly saved aliases are probed."""
from __future__ import annotations

import fcntl
import glob
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import tempfile
import time
import unicodedata

ROOT = Path(__file__).resolve().parents[1]
STORE = ROOT / ".runtime"
SSH = "/usr/bin/ssh"
ALIAS = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,95}")
PORT = 18083
LOCAL = "prism-mac.localhost"
MAC_HOME = Path.home() / ".prism-mac"


def ssh_args(alias):
    # The local target must never resolve through DNS or a user's SSH config.
    if valid_alias(alias).lower() == LOCAL:
        return [SSH, "-F", str(MAC_HOME / "ssh.conf")]
    return [SSH]


def wake_local(alias):
    if valid_alias(alias).lower() == LOCAL:
        from prism_mac import wake
        wake()


def valid_alias(alias):
    if not isinstance(alias, str) or not ALIAS.fullmatch(alias):
        raise ValueError("请输入 SSH 别名，不含用户名、空格或命令参数")
    return alias


def aliases(config=None):
    """Read literal Host declarations only. Never execute Match, ProxyCommand etc."""
    base = Path.home()/".ssh"
    seen, found = set(), {}
    def visit(path, depth):
        if depth > 12 or len(seen) >= 128:
            return
        try:
            path = path.resolve()
            if path in seen or not path.is_file() or path.stat().st_size > 1024*1024:
                return
            seen.add(path)
            lines = path.read_text(errors="replace").splitlines()
        except (OSError, RuntimeError):
            return
        for line in lines:
            try:
                fields = shlex.split(re.sub(r"^\s*(Host|Include)\s*=\s*", r"\1 ", line, flags=re.I),
                                     comments=True)
            except ValueError:
                continue
            if not fields:
                continue
            if fields[0].lower() == "host":
                for item in fields[1:]:
                    if ALIAS.fullmatch(item):
                        found.setdefault(item.lower(), item)
            elif fields[0].lower() == "include":
                for pat in fields[1:]:
                    pat = os.path.expanduser(pat)
                    for name in sorted(glob.glob(str(base/pat)))[:128]:
                        visit(Path(name), depth+1)
    visit(Path(config) if config else base/"config", 0)
    return sorted(found.values(), key=str.lower)


def label(value, alias):
    if not isinstance(value, str) or len(value.strip()) > 24 or any(
            unicodedata.category(c).startswith("C") for c in value):
        raise ValueError("名称限 24 字，请勿使用控制字符")
    return value.strip() or alias[:24]


def snapshot():
    try:
        state = json.loads((STORE/"prism-servers.json").read_text())
    except FileNotFoundError:
        try:
            host = valid_alias((STORE/"studio-host").read_text().strip())
        except FileNotFoundError:
            host = None
        initial = [dict(id="legacy", alias=host, label="主服务器", port=PORT)] if host else []
        return dict(version=1, revision=0, default="", servers=initial)
    try:
        rows=state["servers"]
        if not (state["version"]==1 and type(state["revision"]) is int
                and isinstance(rows,list) and len(rows)<=40
                and len({r["alias"].lower() for r in rows})==len(rows)
                and len({r["id"] for r in rows})==len(rows)
                and len({r["port"] for r in rows})==len(rows)
                and (state["default"]=="" or any(r["id"]==state["default"] for r in rows))):
            raise ValueError()
        for row in rows:
            port=row["port"]
            if (label(row["label"],valid_alias(row["alias"]))!=row["label"]
                    or type(port) is not int or not (
                        (row["id"]=="legacy" and port==PORT)
                        or (re.fullmatch("[0-9a-f]{16}",row["id"]) and 20000<=port<48000))):
                raise ValueError()
    except (KeyError,TypeError,ValueError,AttributeError):
        raise ValueError("本机服务器列表格式异常，已停止连接") from None
    return state


def find(state, key):
    for row in state["servers"]:
        if row["id"] == key:
            return row
    raise ValueError("该服务器已移除，请刷新列表")


def quick(state):
    if state["default"]:
        return find(state, state["default"])
    return state["servers"][0] if len(state["servers"]) == 1 else None


def endpoint(state, alias, name):
    used = {r["port"] for r in state["servers"]}
    for _ in range(100):
        port = 20000+secrets.randbelow(28000)
        if port not in used:
            return dict(alias=alias, label=name, id=secrets.token_hex(8), port=port)
    raise ValueError("没有可用的本地端口")


def change(op, revision, key="", alias="", name=""):
    STORE.mkdir(mode=0o700, exist_ok=True)
    with (STORE/"prism-servers.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = snapshot()
        if state["revision"] != revision:
            raise ValueError("列表已在另一窗口更新，请刷新后重试")
        rows = state["servers"]
        if key and op in ("edit", "remove"):
            from prism_deploy import status
            if (status(find(state, key)["id"]) or {}).get("active"):
                raise ValueError("部署期间无法编辑或移除服务器")
        if op in ("add","edit"):
            row = find(state,key) if op=="edit" else None
            alias = valid_alias(alias)
            name = label(name, alias)
            if any(r is not row and r["alias"].lower()==alias.lower() for r in rows):
                raise ValueError("此 SSH 别名已在列表中")
            if row is None:
                if len(rows) >= 40:
                    raise ValueError("列表已满（40 台）")
                rows.append(endpoint(state,alias,name))
            elif row["alias"] != alias:
                # Never repurpose a previous server's browser storage or tunnel.
                if state["default"]==key:
                    state["default"]=""
                rows[rows.index(row)]=endpoint(state,alias,name)
            else:
                row["label"]=name
        elif op=="remove":
            rows.remove(find(state,key))
            if state["default"]==key:
                state["default"]=""
        elif op=="default":
            state["default"]=find(state,key)["id"] if key else ""
        else:
            raise ValueError("未知操作")
        state["revision"]+=1
        with tempfile.NamedTemporaryFile(mode="w",dir=STORE,delete=False) as f:
            json.dump(state,f,ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        try:
            os.replace(f.name,STORE/"prism-servers.json")
        finally:
            Path(f.name).unlink(missing_ok=True)
        return state


# Return only fixed readiness flags and counts. No names, logs, paths or credentials.
CHECK = """if ! command -v python3 >/dev/null; then echo NO_PYTHON; exit; fi
if ! cd "$HOME/fclaude" 2>/dev/null || ! test -f scripts/fclaude.py; then echo NO_PROJECT; exit; fi
python3 -B - <<'PY'
import sys,json,shutil,platform,os
sys.path.insert(0,'scripts')
r={'tmux':bool(shutil.which('tmux')),'docker':bool(shutil.which('docker'))}
try:
 from fclaude import _airlock_api_request as api
 r['cli']=True
 s=api('GET','/api/status')
 r['arch']=platform.machine()
 r['health']=os.path.isfile('scripts/prism_health.py')
 r['network']=s.get('network')
 r['runtime']=s.get('sandbox_runtime')
 r['luna']=s.get('translator_model')=='gpt-6-luna'
 if s.get('profile')=='prism-standard':
  if os.path.isfile('.runtime/prism-audit/fclaude-sandbox.id'):
   import subprocess
   from pathlib import Path
   r['audit']='unverified'
   try:
    root=Path('.runtime/prism-audit')
    fmt='{{.Id}} {{.State.Status}} {{.HostConfig.NetworkMode}}'
    lines=subprocess.check_output(['docker','inspect','-f',fmt,'fclaude-sandbox','fclaude-gateway'],text=True,stderr=subprocess.DEVNULL,timeout=3).splitlines()
    if lines==[(root/f).read_text().strip()+' running none' for f in ('fclaude-sandbox.id','gateway.id')]:
     r['audit']='running'
     r['behavior']=subprocess.run(['systemctl','is-active','--quiet','prism-behavior'],timeout=2).returncode==0
   except (OSError,subprocess.SubprocessError):
    pass
  r['adapter']=os.path.isfile('.runtime/net/model.enabled') and os.path.exists('.runtime/net/model.sock')
 r.update(service=True,sandbox=bool(s['sandbox_running'] and not s['sandbox_paused']),translation=bool(s['translator_configured']),standard=s.get('profile')=='prism-standard')
 rows=api('GET','/api/sessions')['items']
 r['count']=sum(x['status'] in ('running','busy') for x in rows)
except Exception:
 pass
print(json.dumps(r))
PY
"""


def probe(alias):
    valid_alias(alias)
    start=time.monotonic()
    result=dict(online=False,ready=False,count=None,ms=None,status="SSH 未连接")
    if alias.lower() == LOCAL:
        result["status"]="本机已停止或未就绪 · 连接时自动启动"
    args=[*ssh_args(alias),"-T","-o","BatchMode=yes","-o","StrictHostKeyChecking=yes",
          "-o","ClearAllForwardings=yes","-o","ConnectTimeout=10",alias,"sh -s"]
    try:
        p=subprocess.run(args,input=CHECK.encode(),capture_output=True,timeout=24)
        if p.returncode:
            if b"Permission denied" in p.stderr:
                result["status"]="SSH 认证失败"
            elif b"Host key verification" in p.stderr or b"HOST IDENTIFICATION" in p.stderr:
                result["status"]="请手动核验 SSH 主机密钥"
            return result
        result.update(online=True,ms=round((time.monotonic()-start)*1000))
        line=p.stdout.decode().strip().splitlines()[-1]
        if line in ("NO_PYTHON","NO_PROJECT"):
            result["installable"]=True
            result["status"]="缺少 Python 3" if line=="NO_PYTHON" else "未部署 ~/fclaude"
            return result
        flags=json.loads(line)
        if not isinstance(flags,dict):
            raise ValueError()
        if type(flags.get("count")) is int and flags["count"]>=0:
            result["count"]=flags["count"]
        from prism_health import RUNTIMES
        runtime=flags.get("runtime")
        if flags.get("standard") is False and runtime=="runsc-stealth":
            result["gateway"]=True
        result["environment"]=RUNTIMES.get(runtime,"未知运行时") if isinstance(runtime,str) else "未知运行时"
        if flags.get("arch") in ("x86_64","aarch64"):
            arch="AMD64" if flags["arch"]=="x86_64" else "ARM64"
            route="本地代理" if flags.get("standard") is True else "独立网关"
            if flags.get("audit")=="running":
                route="MITM 网关"
            result["environment"]=arch+" · "+route+" · "+result["environment"]
        result["health"]=flags.get("health") is True
        if flags.get("standard") is True:
            result["environment"]+=(" · Astra 适配器" if flags.get("adapter") is True else " · 主模型待核验")
        if flags.get("luna") is True and flags.get("translation") is True:
            result["environment"]+=" · Luna"
        problems=[]
        for key,why in [("tmux","缺少 tmux"),("docker","缺少 Docker"),("cli","CLI 依赖异常"),
                        ("service","Prism 服务未就绪"),("sandbox","沙箱未运行或暂停"),
                        ("translation","翻译未配置")]:
            if flags.get(key) is not True:
                problems.append(why)
                if key in ("cli","service"):
                    break
        if flags.get("service") and result["count"] is None:
            problems.append("无法读取会话")
        if flags.get("standard") is True:
            result["standard"]=True
            audited=flags.get("audit")=="running"
            if flags.get("audit")=="unverified":
                problems.append("审计链路未确认")
            if audited and flags.get("behavior") is not True:
                problems.append("行为审计未就绪")
            from prism_network import MESSAGES
            network=flags.get("network")
            if isinstance(network,str) and network in MESSAGES:
                result["network"]=network
                if network!="passed":
                    result["status"]=("审计版 · " if flags.get("audit") else "标准版 · ")+MESSAGES[network]
                    return result
            else:
                result["status"]="无法确认网络隔离"
                return result
            ready=not problems or problems==["翻译未配置"]
            detail=["标准版", "仅代理", "无内置 MITM"]
            if flags.get("audit"):
                detail=["审计版"]
                if audited:
                    detail.append("MITM 运行中")
                    if flags.get("behavior") is True:
                        detail.append("行为审计运行中")
            if ready:
                detail.append("终端就绪")
            result.update(ready=ready,status=" · ".join(detail+problems))
            return result
        ready_label="旗舰版 · 独立网关 · 服务就绪" if result.get("gateway") else "服务就绪"
        result.update(ready=not problems,status=ready_label if not problems else " · ".join(problems))
    except subprocess.TimeoutExpired:
        result["status"]="检测超时"
    except (ValueError,IndexError,OSError):
        result["status"]="无法核验部署"
    return result



def gateway_host(row):
    # Legacy stays protected even when offline. Saved aliases may also run a full gateway.
    if row["id"]=="legacy":
        return True
    if row["alias"].lower()==LOCAL:
        return False
    return probe(row["alias"]).get("gateway") is True


def fleet_action(key, revision, action):
    import prism_fleet as fleet
    state = snapshot()
    row = find(state, key)
    if type(revision) is not int or revision != state["revision"]:
        raise ValueError("服务器列表已更新，请刷新")
    if action not in ("inspect", "update", "rollback", "secure", "runtime") or (
        action == "runtime" and key == "legacy"
    ):
        raise ValueError("无效操作或受保护的运行时")
    alias = valid_alias(row["alias"])
    wake_local(alias)
    standard = not gateway_host(row)
    if not standard and action == "runtime":
        raise ValueError("独立网关由旗舰版管理，不能替换为标准版运行时")
    payload = None
    if action == "update":
        payload = fleet.bundle(standard)
    if action == "runtime":
        payload = fleet.bundle(True)["prism_runsc.py"]
    source = Path(fleet.__file__).read_text()
    command = 'cd "$HOME/fclaude" && timeout 300 python3 -B -c ' + shlex.quote(source)
    args = [*ssh_args(alias), "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oClearAllForwardings=yes", "-oForwardAgent=no", "-oConnectTimeout=10",alias,command]
    try:
        p = subprocess.run(args, input=json.dumps([action,standard,payload]).encode(),
                           capture_output=True, timeout=320, check=True)
        return fleet.operations(json.loads(p.stdout),standard)
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError, IndexError):
        raise ValueError("操作未确认，请检查 SSH、服务器类型、权限、版本或备份后刷新") from None


def health_action(key, revision, mode="live"):
    from prism_health import summary
    state = snapshot()
    row = find(state, key)
    if type(revision) is not int or revision != state["revision"] or (key=="legacy" and mode!="gateway"):
        raise ValueError("请选择新版标准服务器并刷新")
    if mode not in ("live", "gateway", "runc", "prism-runsc"):
        raise ValueError("无效检查方式")
    if gateway_host(row):
        if mode not in ("gateway", "live"):
            raise ValueError("独立网关不支持标准版演练")
        mode="gateway"
    elif mode=="gateway":
        raise ValueError("无法确认独立网关，请刷新后重试")
    check = mode in ("live","gateway")
    command = ("prism_health.py " + mode) if check else "prism_trial.py " + mode
    guard = "test ! -e .prism-standard-v1" if mode == "gateway" else "test -f .prism-standard-v1"
    alias = valid_alias(row["alias"])
    wake_local(alias)
    args = [*ssh_args(alias), "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes",
            "-oClearAllForwardings=yes", "-oForwardAgent=no", "-oConnectTimeout=10",
            alias, "cd ~/fclaude && "+guard+" && timeout 500 python3 -B scripts/" + command]
    try:
        p = subprocess.run(args, capture_output=True, timeout=520, check=True)
        if not check:
            if not p.stdout.rstrip().endswith((mode+" automatic recovery confirmed").encode()):
                raise ValueError()
            return ["临时容器 · "+mode, "缺失、错误、不可用、突然断开均阻断",
                    "每种情形各 30 轮 IPv4、IPv6 和代理连接", "自动恢复 HTTPS 通过"]
        return summary(json.loads(p.stdout))
    except (OSError, subprocess.SubprocessError, KeyError, ValueError, TypeError):
        if not check:
            raise ValueError("演练未通过，请检查已安装的运行时、VLESS 或 SS-2022 代理及可用资源") from None
        raise ValueError("无法完成健康检查，请核对 SSH 和组件版本") from None


def network_action(key, revision, action, value=""):
    from prism_network import MESSAGES
    state = snapshot()
    row = find(state, key)
    if key == "legacy" or type(revision) is not int or state["revision"] != revision:
        raise ValueError("仅支持新版标准服务器，请刷新列表")
    if action!="check" and row["alias"].lower()==LOCAL and (MAC_HOME/"transit.py").is_file():
        raise ValueError("本机已启用双跳，请在运行管理中编辑，禁止单跳覆盖")
    if action not in ("check", "set", "clear") or not isinstance(value, str):
        raise ValueError("无效操作")
    if action == "set" and (not value or value == "check" or len(value.encode()) > 4096):
        raise ValueError("请输入完整的代理 URL，特殊字符请使用百分号编码")
    payload = {"clear": "", "set": value, "check": "check"}[action]
    wake_local(row["alias"])
    args = [*ssh_args(row["alias"]), "-T", "-oBatchMode=yes", "-oStrictHostKeyChecking=yes", "-oForwardAgent=no",
            "-oClearAllForwardings=yes", "-oConnectTimeout=10", row["alias"],
            "cd ~/fclaude && test -f .prism-standard-v1 && python3 -B scripts/prism_network.py"]
    try:
        result = subprocess.run(args, input=payload.encode(), capture_output=True, timeout=42)
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError("无法确认代理状态，请刷新后重新预检") from None
    code = result.stdout.decode("ascii", "ignore").strip()
    if code == "rejected":
        raise ValueError("代理 URL 无效，未保存")
    if result.returncode or code not in MESSAGES:
        raise ValueError("无法确认网络状态，请检查 SSH 和标准版服务")
    return MESSAGES[code]


def browser_command(address):
    try:
        browser=(STORE/"prism-browser").read_text().strip()
    except FileNotFoundError:
        browser=""
    return ["/usr/bin/open"]+(["-b","com.google.Chrome"] if browser=="chrome" else [])+[address]


def main(mode,force=False):
    state=snapshot()
    row=None if force else quick(state)
    if not row and mode=="web":
        from prism_picker import launch
        return launch()
    if not row:
        from prism_picker import terminal
        row=terminal()
        if not row:
            return
    connect(mode,row)


def connect(mode,row):
    if mode=="web":
        from prism_web_link import open_console
        return open_console(row)
    path=str(ROOT/"棱镜终端.command")
    os.execve(path,[path],dict(os.environ,FCLAUDE_SSH_HOST=row["alias"]))


if __name__=="__main__":
    try:
        mode=sys.argv[1]
        os.chdir(ROOT)
        if mode=="web" and os.environ.get("FCLAUDE_SSH_HOST") and "--servers" not in sys.argv:
            alias=valid_alias(os.environ["FCLAUDE_SSH_HOST"])
            state=snapshot()
            row=next((r for r in state["servers"] if r["alias"]==alias),None)
            if not row:
                raise ValueError("请在服务器管理中添加该别名后再打开 Web")
            connect(mode,row)
        else:
            main(mode,"--servers" in sys.argv)
    except (ValueError,OSError,subprocess.SubprocessError) as exc:
        sys.exit(str(exc) if isinstance(exc,ValueError) else "本机无法打开棱镜，请检查 SSH 和服务器配置")
