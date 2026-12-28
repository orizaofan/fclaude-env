"""Connect extra hosts through separate private SSH sockets and local origins."""
from __future__ import annotations

import fcntl
import hmac
import html
import http.client
from http.cookies import SimpleCookie, CookieError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import time
from urllib.parse import urlsplit

import prism_hosts as hosts
import studio_web

UPSTREAM="127.0.0.1:18083"
LOGIN="""cd ~/fclaude && python3 -B - <<'PY'
import sys
sys.path.insert(0,'scripts')
from fclaude import _airlock_api_request
if _airlock_api_request("GET","/api/status").get("sandbox_runtime")=="runsc-stealth":
    from prism_health import gateway_ready
    if not gateway_ready(): sys.exit(42)
print(_airlock_api_request("POST","/api/console-link",{})["ticket"])
PY
"""


def paths(row):
    stem=".runtime/p-"+row["id"]
    return stem+".ctl",stem+".http",stem+".lock"


def ticket(alias,ctl):
    proc=subprocess.run([*hosts.ssh_args(alias),"-S",str(ctl),"-T","-o","BatchMode=yes",
                         "-o","ProxyCommand=false",alias,"sh -s"],input=LOGIN.encode(),
                        capture_output=True,timeout=50)
    if proc.returncode==42:
        raise ValueError("内部网络或网关 HTTPS 预检失败，已停止连接")
    code=proc.stdout.strip().decode("ascii",errors="replace")
    if proc.returncode or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}",code):
        raise ValueError("无法取得登录链接，请检查 SSH 和远端 Prism 服务")
    return code


def open_console(row):
    host=hosts.valid_alias(row["alias"])
    hosts.wake_local(host)
    if row["id"]=="legacy":
        studio_web.ensure(host)
        ctl=studio_web.control_path(host)
        authority=UPSTREAM
    else:
        ensure(row)
        ctl=paths(row)[0]
        authority="localhost:"+str(row["port"])
    # Keep the one-use login exchange on the previously selected SSH master.
    address="http://"+authority+"/console?ticket="+ticket(host,ctl)
    if subprocess.call(hosts.browser_command(address),stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL):
        raise ValueError("无法打开默认浏览器")


class LocalConnection(http.client.HTTPConnection):
    def __init__(self,path):
        super().__init__(UPSTREAM,timeout=145)
        self.path=path

    def connect(self):
        self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class Forward(BaseHTTPRequestHandler):
    def log_message(self,*args):
        pass

    def forward(self):
        server=self.server
        uri=urlsplit(self.path)
        origin=self.headers.get("Origin")
        if (self.headers.get_all("Host")!=[server.authority] or uri.netloc or uri.scheme or
                not self.path.startswith("/") or self.path.startswith("//") or
                (origin is not None and origin!="http://"+server.authority) or
                (self.command=="POST" and (not origin or self.headers.get_content_type()!="application/json")) or
                uri.path=="/api/console-link" or self.headers.get("Transfer-Encoding")):
            return self.send_error(403)
        server.active=time.monotonic()
        headers={"Host":UPSTREAM,"Connection":"close"}
        if origin:
            headers["Origin"]="http://"+UPSTREAM
        data=None
        if self.command=="POST":
            length=int(self.headers.get("Content-Length","0"))
            if not 0<=length<=12*1024*1024:
                return self.send_error(413)
            data=self.rfile.read(length)
            headers["Content-Type"]="application/json"
            if self.headers.get("X-Studio-Console")=="1":
                headers["X-Studio-Console"]="1"
        jar=SimpleCookie()
        jar.load(self.headers.get("Cookie",""))
        # Browser cookies are not port scoped. Only this listener's opaque handle
        # may select its in-memory upstream session. Never relay other cookies.
        local=jar.get(server.cookie)
        if local and hmac.compare_digest(local.value,server.handle) and server.upstream:
            headers["Cookie"]="fclaude_airlock="+server.upstream
        conn=LocalConnection(server.path)
        try:
            conn.request(self.command,self.path,body=data,headers=headers)
            res=conn.getresponse()
            page=None
            if res.status==200 and uri.path in ("/console","/") and res.getheader("Content-Type","").startswith("text/html"):
                # Label only the local tab and header, leaving terminal and API data untouched.
                try:
                    title=hosts.find(hosts.snapshot(),server.key)["label"]
                except (OSError,ValueError):
                    title=server.label
                name=html.escape(title).encode()
                page=res.read().replace(b"<title>",b"<title>"+name+" · ".encode(),1)
                page=page.replace("<span>Prism 棱镜</span>".encode(),b"<span>"+name+b"</span>",1)
            self.send_response(res.status)
            for k,v in res.getheaders():
                if page is not None and k.lower()=="content-length":
                    v=str(len(page))
                if k.lower() in {"content-type","content-length","cache-control","location",
                                 "content-security-policy","x-content-type-options","referrer-policy"}:
                    self.send_header(k,v)
            if res.status==302 and uri.path=="/console" and res.getheader("Set-Cookie"):
                auth=SimpleCookie()
                auth.load(res.getheader("Set-Cookie"))
                server.upstream=auth["fclaude_airlock"].value
                self.send_header("Set-Cookie",f"{server.cookie}={server.handle}; HttpOnly; SameSite=Strict; Path=/")
            self.send_header("Connection","close")
            self.end_headers()
            if page is not None:
                self.wfile.write(page)
                return
            while True:
                chunk=res.read1(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                server.active=time.monotonic()
        finally:
            conn.close()

    def do_GET(self):
        try:
            self.forward()
        except (OSError,ValueError,http.client.HTTPException,CookieError):
            self.close_connection=True

    do_POST=do_GET


class Bridge(ThreadingHTTPServer):
    daemon_threads=True
    def __init__(self,row,listener=None):
        super().__init__(("127.0.0.1",row["port"]),Forward,bind_and_activate=listener is None)
        if listener is not None:
            self.socket.close()
            self.socket=listener
            self.server_port=listener.getsockname()[1]
            if self.server_port!=row["port"]:
                raise ValueError("本机端口不匹配")
        self.authority=f"localhost:{self.server_port}"
        self.key=row["id"]
        self.label=row.get("label","Prism")
        self.cookie="prism_"+row["id"]
        self.handle=secrets.token_urlsafe(32)
        self.upstream=None
        self.path=paths(row)[1]
        self.active=time.monotonic()
        self.timeout=1

    def handle_error(self,*args):
        pass


def alive(row):
    ctl,path,_=paths(row)
    if not Path(path).is_socket():
        return False
    return subprocess.run([*hosts.ssh_args(row["alias"]),"-S",ctl,"-O","check",row["alias"]],
                          capture_output=True,timeout=3).returncode==0


def ensure(row):
    # Claim both the local port and the per-host lock before creating any ticket.
    ctl,path,lock=paths(row)
    with open(lock,"a") as guard:
        try:
            fcntl.flock(guard,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            child=None
        else:
            with Bridge(row) as server:
                child=subprocess.Popen([sys.executable,"-B",str(Path(__file__).resolve()),
                                        row["id"],str(guard.fileno()),str(server.fileno())],
                        stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                        pass_fds=(guard.fileno(),server.fileno()),start_new_session=True)
    for _ in range(80):
        if child and child.poll() is not None:
            break
        if alive(row):
            return
        time.sleep(.25)
    raise ValueError("无法连接，检查 SSH 信任、免密登录及本地端口")


def serve(row,guard,fd):
    ctl,path,_=paths(row)
    with os.fdopen(guard,"a"), socket.socket(fileno=fd) as listener:
        # The parent binds the port first to prevent reuse by an unrelated server.
        server=Bridge(row,listener)
        failures=0
        while time.monotonic()-server.active<studio_web.IDLE_SECONDS:
            if not all(studio_web.free_control_path(Path(p)) for p in (ctl,path)):
                return
            with subprocess.Popen([*hosts.ssh_args(row["alias"]),"-M","-N","-S",ctl,"-o","BatchMode=yes",
                    "-o","StrictHostKeyChecking=yes","-o","ExitOnForwardFailure=yes",
                    "-o","ConnectTimeout=10","-o","ServerAliveInterval=5","-o","ServerAliveCountMax=2",
                    "-L",path+":"+UPSTREAM,row["alias"]]) as master:
                try:
                    while master.poll() is None:
                        if time.monotonic()-server.active>=studio_web.IDLE_SECONDS:
                            return
                        if Path(path).is_socket():
                            failures=0
                            server.handle_request()
                        else:
                            time.sleep(.2)
                finally:
                    if master.poll() is None:
                        master.terminate()
            failures+=1
            if failures>=5:
                return
            time.sleep(min(2**failures,12))


if __name__=="__main__":
    os.chdir(hosts.ROOT)
    serve(hosts.find(hosts.snapshot(),sys.argv[1]),int(sys.argv[2]),int(sys.argv[3]))
