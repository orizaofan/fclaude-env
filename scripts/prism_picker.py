"""Local-only server pickers for Terminal and a short-lived browser window."""
from __future__ import annotations

import curses
from concurrent.futures import ThreadPoolExecutor
import hmac
import json
import os
from pathlib import Path
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import subprocess
import sys
import time
import unicodedata

import prism_hosts as hosts
import prism_deploy as deploy


def clip(text, limit):
    result=""
    for ch in text:
        limit-=2 if unicodedata.east_asian_width(ch) in ("W","F") else 1
        if limit<0:
            break
        result+=ch
    return result


def draw(win,y,text,attr=0):
    h,w=win.getmaxyx()
    if 0<=y<h:
        try:
            win.addstr(y,0,clip(text,w-1),attr)
        except curses.error:
            pass


def ask(win,title,initial="",secret=False):
    value=initial
    win.timeout(-1)
    try:
        curses.curs_set(1)
        while True:
            win.erase()
            draw(win,1,"  "+title,curses.A_BOLD)
            draw(win,3,"  Enter 保存    Esc 取消    Ctrl+U 清空")
            draw(win,5,"  › "+("•"*min(len(value),48) if secret else value))
            if secret:
                draw(win,7,"  粘贴 VLESS 或 SS-2022 分享链接，也支持 HTTP(S) 和 SOCKS5。")
                draw(win,8,"  HTTPS 代理可加密上游认证。特殊字符需百分号编码。")
            k=win.get_wch()
            if k=="\x1b":
                raise ValueError("已取消")
            if k in ("\r","\n",curses.KEY_ENTER):
                return value.strip()
            if k in ("\x7f","\x08",curses.KEY_BACKSPACE):
                value=value[:-1]
            elif k=="\x15":
                value=""
            elif isinstance(k,str) and k.isprintable() and len(value)<(4097 if secret else 96):
                value+=k
    finally:
        curses.curs_set(0)
        win.timeout(250)


def status(info):
    if not info:
        return "检测中…"
    if not info["online"]:
        return "○ "+info["status"]
    count=info["count"]
    return "● 在线  "+str(info["ms"])+" ms  "+(str(count) if count is not None else "–")+" 个会话  "+info["status"]


def network_dialog(win, row, rev):
    if row["id"] == "legacy" or row.get("gateway"):
        raise ValueError("此服务器由独立网关管控，不支持此操作")
    win.timeout(-1)
    try:
        win.erase()
        draw(win,1,"  网络保护 · "+row["alias"],curses.A_BOLD)
        draw(win,3,"  同一台服务器的所有标准终端共用一个上游。")
        draw(win,4,"  更换或清除代理会中断现有连接。凭据仅存于目标宿主机。")
        draw(win,6,"  S 设置代理    Enter 重新预检    D 清除并断网    Esc 返回")
        choice=win.get_wch()
        value=""
        if choice in ("s","S"):
            value=ask(win,"代理 URL · 输入已隐藏",secret=True)
            action="set"
        elif choice in ("d","D"):
            if ask(win,"输入 yes 清除该服务器的代理并断网")!="yes":
                return "已取消"
            action="clear"
        elif choice in ("\r","\n",curses.KEY_ENTER):
            action="check"
        else:
            return "已取消"
        win.erase()
        draw(win,1,"  正在检查容器隔离和代理 HTTPS 连通性…")
        win.refresh()
        return hosts.network_action(row["id"],rev,action,value)
    finally:
        win.timeout(250)



def fleet_dialog(win, row, revision, pool):
    actions={"u":"update","b":"rollback","s":"secure","r":"inspect"}
    if row["id"]!="legacy" and not row.get("gateway"):
        actions["g"]="runtime"
    prompts={"update":"升级控制台组件并备份，现有服务继续运行",
             "rollback":"恢复上次升级前的组件，现有服务继续运行",
             "secure":"仅收紧已有凭据文件的组和其他用户权限",
             "runtime":"校验或升级标准 gVisor 注册，必要时重载 Docker 配置，保留现有容器"}
    def run(op):
        return pool.submit(hosts.fleet_action,row["id"],revision,op)
    task=run("inspect")
    confirm=None
    while True:
        win.erase()
        h,_=win.getmaxyx()
        draw(win,1,"  版本与审计 · "+row["label"],curses.A_BOLD)
        ready=task.done()
        if ready:
            try:
                lines=task.result()
            except ValueError as exc:
                lines=[str(exc)]
            for i,line in enumerate(lines[:max(0,h-7)]):
                draw(win,3+i,"  "+line)
            if confirm:
                draw(win,h-3,"  "+prompts[confirm],curses.A_BOLD)
                draw(win,h-2,"  Enter 确认  Esc 取消")
            else:
                draw(win,h-3,"  U 升级组件  B 回滚组件  S 收紧权限"+("  G 升级运行时" if "g" in actions else ""))
                draw(win,h-2,"  R 刷新  Esc 返回")
        else:
            draw(win,3,"  操作中…  Esc 返回，任务继续")
        win.refresh()
        try:
            key=win.get_wch()
        except curses.error:
            continue
        if key in ("q","\x1b"):
            if confirm:
                confirm=None
                continue
            return
        if not ready:
            continue
        if confirm and key in ("\n","\r",curses.KEY_ENTER):
            task=run(confirm)
            confirm=None
        elif not confirm and isinstance(key,str) and key.lower() in actions:
            op=actions[key.lower()]
            if op=="inspect":
                task=run(op)
            else:
                confirm=op



def operations_dialog(win,row,revision,pool):
    import prism_control as control
    modes={"r":"overview","t":"trial","i":"build","p":"plan","b":"backup",
           "v":"verify","o":"restore","m":"enable","d":"disable"}
    modes["a"]="apply"
    mac=control.kind(row)=="mac"
    if mac:
        modes.update(c="chain",x="validate")
    prompts={"restore":"恢复最近快照中的部署文件，保留工作区和会话",
             "apply":"隔离试跑并应用配额，有活动会话时拒绝更改",
             "chain":"更新双跳，有活动会话时拒绝更改，失败恢复原设置",
             "build":"构建统一镜像并隔离试跑，保留现有容器",
             "disable":"暂停这台服务器的状态通知"}
    def start(op,params=None):
        return pool.submit(control.manage,row["id"],revision,op,params)
    task=start("overview")
    pending=None
    offset=0
    while True:
        win.erase()
        h,_=win.getmaxyx()
        draw(win,1,"  运行管理 · "+row["label"],curses.A_BOLD)
        ready=task.done()
        if ready:
            try:
                lines=task.result()
            except ValueError as exc:
                lines=[str(exc)]
            visible=max(1,h-9)
            offset=min(max(0,offset),max(0,len(lines)-visible))
            for i,line in enumerate(lines[offset:offset+visible]):
                draw(win,3+i,"  "+line,curses.A_BOLD if i==0 else 0)
        else:
            draw(win,3,"  处理中…  Esc 返回，任务继续")
        if pending:
            draw(win,h-4,"  "+prompts[pending[0]],curses.A_BOLD)
            draw(win,h-3,"  Enter 确认  Esc 取消")
        elif ready:
            draw(win,h-5,"  T 隔离试跑  I 构建镜像  P 保存配额"+("  A 应用配额" if "a" in modes else ""))
            draw(win,h-4,"  B 备份  V 还原校验  O 恢复最近快照  M 开启监控  D 暂停")
            if mac:draw(win,h-3,"  C 编辑双跳  X 校验双跳 · 香港中转由本机 SSH 固定")
            draw(win,h-2,"  R 刷新  ↑↓ 滚动  Esc 返回")
        win.refresh()
        try:key=win.get_wch()
        except curses.error:continue
        if key in ("q","\x1b"):
            if pending:
                pending=None
                continue
            return
        if not ready:continue
        if pending:
            if key in ("\n","\r",curses.KEY_ENTER):
                task=start(*pending)
                pending=None
            continue
        if key in (curses.KEY_DOWN,curses.KEY_UP):
            offset+=1 if key==curses.KEY_DOWN else -1
            continue
        if not isinstance(key,str) or key.lower() not in modes:continue
        op=modes[key.lower()]
        args={}
        offset=0
        try:
            if op in ("plan","apply"):
                raw=ask(win,"CPU 核数、内存 MiB、进程上限（空格分隔）","1 2048 512")
                cpu,mem,pids=raw.split()
                args["values"]=[float(cpu),int(mem),int(pids)]
            if op=="chain":
                args["entry"]=ask(win,"香港 VLESS · 留空保留 · 仅限已固定的 SSH 目标",secret=True)
                args["exit"]=ask(win,"台湾 SS-2022 · 留空保留",secret=True)
            if op in prompts:pending=(op,args)
            else:task=start(op,args)
        except ValueError:
            draw(win,h-2,"  已取消或格式错误，按 R 刷新")
            win.refresh()
            curses.napms(750)


def health_dialog(win, row, revision, pool):
    gateway=row["id"]=="legacy" or row.get("gateway")
    task = None
    mode="gateway" if gateway else "live"
    while True:
        win.erase()
        draw(win, 1, "  健康检查 · " + row["label"], curses.A_BOLD)
        draw(win, 2, "  内部网络与独立网关 · 不切断在线代理" if gateway else "  1 在线检查    2 runc 断网演练    3 gVisor 断网演练")
        draw(win, 3, "  在线检查 · 测试图和短句可能产生模型及翻译费用。" if mode in ("live","gateway") else
             "  临时容器 · "+mode+" · 需要已安装运行时和 VLESS / SS-2022，约两分钟")
        if task is None:
            draw(win, 5, "  Enter 开始    Esc 返回")
        elif not task.done():
            draw(win, 5, "  正在检查…    Esc 返回，检查继续")
        else:
            for i, line in enumerate(task.result()):
                draw(win, 5+i, "  " + line, curses.A_BOLD if i == 0 else 0)
            draw(win, 13, "  Esc 返回")
        win.refresh()
        try:
            key = win.get_wch()
        except curses.error:
            continue
        if key in ("q", "\x1b"):
            return
        if not gateway and task is None and key in ("1","2","3"):
            mode={"1":"live","2":"runc","3":"prism-runsc"}[key]
        if task is None and key in ("\n", "\r", curses.KEY_ENTER):
            task = pool.submit(hosts.health_action, row["id"], revision, mode)


def confirm_deploy(win, row, existing=False):
    if row["id"] == "legacy" or row.get("gateway"):
        raise ValueError("旗舰版受保护，不适用标准版部署")
    win.timeout(-1)
    runtime = "runc"
    try:
        while True:
            win.erase()
            draw(win, 1, "  标准版 Prism · " + ("重新验收" if existing else "一键部署"), curses.A_BOLD)
            draw(win, 2, "  SSH 目标  " + row["alias"], curses.A_REVERSE)
            draw(win, 4, "  Ubuntu 22.04 / 24.04 或 Debian 12 / 13 · root 或免密 sudo")
            draw(win, 5, "  安装 Docker、tmux、Claude Code 和 Prism，并启用开机自启。")
            draw(win, 6, "  默认断网。按 N 配置代理。标准版不含内置 MITM 审计。")
            draw(win, 7, "  已部署的标准版仅复验，其他已有项目不会覆盖。")
            if existing:
                draw(win, 8, "  保留现有容器及运行时。已配置的模型和翻译将实测，可能产生费用。")
            else:
                draw(win, 8, "  G 切换运行时    " + ("标准 gVisor · 注册独立运行时并重载 Docker" if runtime == "prism-runsc" else "runc · Docker 容器"))
            draw(win, 10, "  Enter 确认    Esc 取消", curses.A_BOLD)
            key = win.get_wch()
            if key in ("\r", "\n", curses.KEY_ENTER):
                return runtime
            if not existing and key in ("g", "G"):
                runtime = "runc" if runtime == "prism-runsc" else "prism-runsc"
            if key in ("q", "\x1b"):
                return False
    finally:
        win.timeout(250)


def picker(win):
    curses.curs_set(0)
    win.timeout(250)
    pool=ThreadPoolExecutor(max_workers=5)
    pending={}
    active=set()
    pos=0
    note="选择服务器，按 Enter 连接    Shift 点击 Dock 可随时管理"
    importing=False
    state=hosts.snapshot()
    options=[]
    try:
        while True:
            for item in state["servers"]:
                key=item["id"]
                item["job"]=deploy.status(key)
                if (item["job"] or {}).get("active"):
                    active.add(key)
                elif key in active or key not in pending:
                    active.discard(key)
                    pending[key]=pool.submit(hosts.probe,item["alias"])
            items=options if importing else state["servers"]
            pos=max(0,min(pos,len(items)-1))
            win.erase()
            h,w=win.getmaxyx()
            draw(win,1,"  ◢  Prism 棱镜    /    "+("导入 SSH 别名" if importing else "服务器管理"),curses.A_BOLD)
            draw(win,3,"  仅列出本机配置的具体别名，选中后才连接" if importing else
                 "  "+str(len(items))+" 台服务器    ★ 默认    检测耗时包含 SSH 和服务检查")
            step=1 if importing else 3
            n=max(1,(h-10)//step)
            start=max(0,pos-n+1)
            for i,r in enumerate(items[start:start+n],start):
                y=5+(i-start)*step
                mark="  › " if pos==i else "    "
                if importing:
                    line=r
                else:
                    future=pending.get(r["id"])
                    info=future.result() if future and future.done() else None
                    line=("★ " if r["id"]==state["default"] else "")+r["label"]+"    "+r["alias"]
                    job=r["job"]
                    r["gateway"]=bool(info and info.get("gateway"))
                    if job and not job["active"] and not r["gateway"]:
                        line+="    上次 · "+job["text"]
                    if info:
                        draw(win,y+2,"      "+info.get("environment",""),curses.A_DIM)
                    draw(win,y+1,"      "+(job["text"] if job and job["active"] else status(info)))
                draw(win,y,mark+line,curses.A_REVERSE if i==pos else 0)
            if not items:
                draw(win,5,"  没有可导入的 SSH 别名" if importing else "  还没有服务器。按 I 导入或 A 添加。")
            draw(win,h-4,"  "+note,curses.A_BOLD)
            if not importing:
                draw(win,h-3,"  O 运行管理  V 版本与审计  H 健康检查  P/F7 部署  N 网络保护  F2 添加  F3 导入  F4 编辑  F5 刷新  F6 默认  F8 移除",curses.A_DIM)
            draw(win,h-2,"  ↑↓ 选择  Enter 导入  Esc 返回" if importing else
                 "  Enter 连接  A 添加  I 导入  E 编辑  D 移除  S 默认  R 刷新  Q 退出")
            try:
                k=win.get_wch()
            except curses.error:
                continue
            k={curses.KEY_F2:"a",curses.KEY_F3:"i",curses.KEY_F4:"e",curses.KEY_F5:"r",
               curses.KEY_F6:"s",curses.KEY_F7:"p",curses.KEY_F8:"d"}.get(k,k)
            if isinstance(k,str):
                k=k.lower()
            try:
                if k in ("q","\x1b"):
                    if not importing:
                        return
                    importing=False
                    pos=0
                    continue
                if k in (curses.KEY_UP,"k",curses.KEY_DOWN,"j"):
                    pos=(pos+(1 if k in (curses.KEY_DOWN,"j") else -1))%max(1,len(items))
                    continue
                enter=k in ("\r","\n",curses.KEY_ENTER)
                if importing and not (enter and items):
                    continue
                if k=="i":
                    saved={r["alias"].lower() for r in state["servers"]}
                    options=[x for x in hosts.aliases() if x.lower() not in saved]
                    importing=True
                    pos=0
                    continue
                row=items[pos] if items else None
                rev=state["revision"]
                if importing or k=="a" or (k=="e" and row):
                    edit=k=="e"
                    alias=row if importing else ask(win,"SSH 别名",row["alias"] if edit else "")
                    hosts.valid_alias(alias)
                    name=ask(win,"显示名称",row["label"] if edit else alias[:24])
                    state=hosts.change("edit" if edit else "add",rev,row["id"] if edit else "",alias,name)
                    if not edit:
                        pos=len(state["servers"])-1
                    importing=False
                    note="已保存 · 正在检查部署"
                elif k=="r":
                    state=hosts.snapshot()
                    for key in list(pending):
                        if pending[key].done():
                            del pending[key]
                    note="正在刷新"
                elif row and row["id"] in active and (enter or k in ("p","n","h","v","o")):
                    note="部署进行中，可退出管理页，稍后回来查看"
                elif row and (k=="o" or (k=="n" and row["alias"].lower()==hosts.LOCAL and (hosts.MAC_HOME/"transit.py").is_file())):
                    operations_dialog(win,row,rev,pool)
                elif row and k=="n":
                    note=network_dialog(win,row,rev)
                    pending[row["id"]]=pool.submit(hosts.probe,row["alias"])
                elif row and k=="v":
                    fleet_dialog(win,row,rev,pool)
                    pending[row["id"]]=pool.submit(hosts.probe,row["alias"])
                elif row and k=="h":
                    health_dialog(win,row,rev,pool)
                elif row and k=="p":
                    selected=pending.get(row["id"])
                    existing=selected and selected.done() and selected.result().get("standard")
                    runtime=confirm_deploy(win,row,existing)
                    if runtime:
                        if runtime=="runc":
                            deploy.start(row["id"],rev)
                        else:
                            deploy.start(row["id"],rev,runtime)
                        active.add(row["id"])
                        note="部署已提交，可退出管理页，稍后回来查看"
                elif row and k=="d":
                    if ask(win,"仅移除本机记录「"+row["label"]+"」？输入 yes 确认")=="yes":
                        state=hosts.change("remove",rev,row["id"])
                        note="已移除，本机以外的数据与进程均保留"
                elif row and k=="s":
                    state=hosts.change("default",rev,"" if row["id"]==state["default"] else row["id"])
                    note="已设为默认，启动时直连" if state["default"] else "已取消默认"
                elif row and enter:
                    return hosts.find(hosts.snapshot(),row["id"])
            except (ValueError, OSError) as exc:
                note=str(exc) if isinstance(exc,ValueError) else "本机无法保存或启动任务"
                state=hosts.snapshot()
    finally:
        pool.shutdown(wait=False,cancel_futures=True)


def terminal():
    os.environ.setdefault("ESCDELAY","40")
    return curses.wrapper(picker)


class Manager(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self):
        super().__init__(("127.0.0.1",0),Handler)
        self.secret=secrets.token_urlsafe(32)
        self.origin="http://127.0.0.1:"+str(self.server_port)
        self.timeout=2
        self.active=time.monotonic()

    def handle_error(self,*args):
        pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def reply(self,code,data,kind="application/json"):
        body=data if isinstance(data,bytes) else json.dumps(data).encode()
        self.send_response(code)
        self.send_header("Cache-Control","no-store")
        self.send_header("Content-Type",kind+"; charset=utf-8")
        self.send_header("Content-Length",str(len(body)))
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Content-Security-Policy","default-src 'none'; frame-ancestors 'none'; "
                         "connect-src 'self'; script-src 'self'; style-src 'unsafe-inline'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        assets={"/":("prism_servers.html","text/html"),"/app.js":("prism_servers.js","text/javascript")}
        if self.path not in assets or "http://"+self.headers.get("Host","")!=self.server.origin:
            return self.reply(404,{})
        name,kind=assets[self.path]
        self.reply(200,Path(__file__).with_name(name).read_bytes(),kind)

    def do_POST(self):
        if (self.path!="/manage" or "http://"+self.headers.get("Host","")!=self.server.origin
                or self.headers.get("Origin")!=self.server.origin
                or not hmac.compare_digest(self.headers.get("X-Prism-Manager",""),self.server.secret)
                or self.headers.get_content_type()!="application/json"):
            return self.reply(403,{})
        try:
            size=int(self.headers.get("Content-Length","0"))
            if not 0<size<=16384:
                raise ValueError("无效请求")
            req=json.loads(self.rfile.read(size))
            self.server.active=time.monotonic()
            op=req["op"]
            state=hosts.snapshot()
            if op=="list":
                jobs={r["id"]:deploy.status(r["id"]) for r in state["servers"]}
                for r in state["servers"]:
                    r["transit"]=r["alias"].lower()==hosts.LOCAL and (hosts.MAC_HOME/"transit.py").is_file()
                return self.reply(200,dict(state,aliases=hosts.aliases(),jobs=jobs))
            key=req.get("id","")
            if op=="deploy":
                return self.reply(200,deploy.start(key,req["revision"],req.get("runtime","runc")))
            if op=="ops":
                import prism_control
                return self.reply(200,{"items":prism_control.manage(key,req["revision"],req["action"],req.get("params"))})
            if op=="fleet":
                return self.reply(200,{"items":hosts.fleet_action(key,req["revision"],req["action"])})
            if op=="health":
                return self.reply(200,{"items":hosts.health_action(key,req["revision"],req.get("mode","live"))})
            if op=="deployment":
                return self.reply(200,deploy.status(hosts.find(state,key)["id"]))
            if op=="network":
                result=hosts.network_action(key,req["revision"],req["action"],req.get("value",""))
                return self.reply(200,{"message":result})
            if op in ("probe","connect"):
                row=hosts.find(state,key)
                if op=="probe":
                    return self.reply(200,hosts.probe(row["alias"]))
                from prism_web_link import open_console
                open_console(row)
                return self.reply(200,{})
            hosts.change(op,req["revision"],key,req.get("alias",""),req.get("name",""))
            self.reply(200,{})
        except (KeyError,TypeError,ValueError) as exc:
            self.reply(400,{"error":str(exc) if isinstance(exc,ValueError) else "无效请求"})
        except (OSError,subprocess.SubprocessError,SystemExit):
            self.reply(503,{"error":"无法连接，请检查本地端口、SSH 和 Prism 服务"})

def launch():
    subprocess.Popen([sys.executable,"-B",str(Path(__file__).resolve()),"web"],
                     start_new_session=True,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL)


if __name__=="__main__":
    with Manager() as server:
        subprocess.run(hosts.browser_command(server.origin+"/#"+server.secret),check=True)
        while time.monotonic()-server.active<900:
            server.handle_request()
