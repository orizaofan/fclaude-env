"""Host-only session index and short-lived clipboard attachments."""
from __future__ import annotations

import base64
import hashlib
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import struct
import subprocess
import threading
import time
import zlib

KEY = re.compile(r"prism-[a-f0-9]{12}")
MARKER = re.compile(r"\[截图:([a-f0-9]{16})\]")
MAX_IMAGE = 8 * 1024 * 1024

LANG_ENV = "PRISM_REPLY_LANGUAGE"
LANG_NAMES = {"en": "English", "en-US": "American English", "zh-CN": "Simplified Chinese",
              "zh-TW": "Traditional Chinese (Taiwan)", "ja-JP": "Japanese", "de-DE": "German"}


def language_code(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z]{2,3}(?:-[A-Z][a-z]{3})?(?:-[A-Z]{2}|-[0-9]{3})?", value):
        raise ValueError("语言代码格式无效，请使用 en-US、zh-TW 或 ja-JP 等格式")
    return value


def reply_hint(code):
    return "Reply in " + LANG_NAMES.get(language_code(code), code) + " for this turn."


def reply_settings(session):
    # Claude reads --settings once. This process-local hook looks up only the
    # selected session's locale at submit time. It never reads prompt stdin.
    script = """
import re, subprocess, sys
code = subprocess.check_output(['tmux','show-environment','-t','='+sys.argv[1],
                                'PRISM_REPLY_LANGUAGE'],timeout=2,text=True).strip().partition('=')[2]
if re.fullmatch(r'[a-z]{2,3}(?:-[A-Z][a-z]{3})?(?:-[A-Z]{2}|-[0-9]{3})?',code):
    print('Reply in ' + NAMES.get(code,code) + ' for this turn.')
""".replace("NAMES", repr(LANG_NAMES))
    command = shlex.join(["/usr/bin/python3", "-IB", "-c", script, session])
    return json.dumps({
        "language": "the language selected by Prism for the current turn",
        "hooks": {"UserPromptSubmit": [{"hooks": [
            {"type": "command", "command": command, "timeout": 4}
        ]}]},
    })


def session_key():
    key = os.environ.get("PRISM_SESSION", "main")
    if key != "main" and not KEY.fullmatch(key):
        raise ValueError("无效会话")
    return key


def session_dir(root):
    key = session_key()
    return root if key == "main" else root / "sessions" / key


# Runs as the normal sandbox user. Share the configured model, never the
# original transcript directory. Only inherit existing workspace acceptance.
BOOTSTRAP = """
import json, os, pathlib, sys
home = pathlib.Path.home()
root = home / '.claude' / 'prism' / sys.argv[1]
os.umask(0o077)
root.mkdir(parents=True, exist_ok=True)
settings = root / 'settings.json'
if not settings.is_symlink() and not settings.exists():
    settings.symlink_to(home / '.claude' / 'settings.json')
config = root / '.claude.json'
if not config.exists():
    src = json.loads((home / '.claude.json').read_text())
    cfg = {k:src[k] for k in ('hasCompletedOnboarding','lastOnboardingVersion','theme') if k in src}
    cwd = os.getcwd()
    if src.get('projects',{}).get(cwd,{}).get('hasTrustDialogAccepted') is True:
        cfg['projects'] = {cwd:{'hasTrustDialogAccepted':True}}
    with config.open('x') as f:
        json.dump(cfg, f)
os.environ['CLAUDE_CONFIG_DIR'] = str(root)
resume = ['--continue'] if any((root/'projects').glob('*/*.jsonl')) else []
os.execvp('claude', ['claude', *resume, '--settings', sys.argv[2]])
"""


# One Docker exec per list refresh. Only status and opaque tmux/process IDs
# cross the sandbox boundary. Never export screen text or type /exit.
TMUX_NAMES = r"""
import os, subprocess
def names_now():
    result = subprocess.run(['tmux','list-sessions','-F','#{session_name}'],
                            env=dict(os.environ, LC_ALL='C'), text=True, capture_output=True)
    if result.returncode:
        # A completely stopped tmux server is distinct from a failed docker exec.
        msg = result.stderr.strip()
        if (msg.startswith('no server running on ') or
                (msg.startswith('error connecting to ') and msg.endswith('(No such file or directory)'))):
            return set()
        raise RuntimeError()
    return set(result.stdout.splitlines())
"""

PROBE = TMUX_NAMES + r"""
import json, re, sys, time

def tm(*args):
    return subprocess.check_output(['tmux', *args], text=True)

def inspect(name):
    fmt = '#{session_id} #{session_windows} #{window_panes} #{pane_id} #{pane_pid} #{pane_in_mode} #{session_grouped}'
    sid, windows, panes, pane, pid, mode, group = tm('display-message','-p','-t','='+name+':',fmt).split()
    if not re.fullmatch(r'\$\d+',sid) or not re.fullmatch(r'%\d+',pane) or not pid.isdigit():
        raise ValueError()
    text = tm('capture-pane','-p','-t',pane).strip().splitlines()
    tail = '\n'.join(text[-8:])
    busy = re.search(r'esc to (?:interrupt|cancel)|waiting for approval|do you want to proceed|(?:^|\n)\s*[✢✳✶✻✽∴·✷].{1,64}…', tail, re.I)
    status = 'busy' if busy else 'running'
    if windows!='1' or panes!='1' or group!='0' or mode!='0':
        status = 'unknown'
    info = {'identity':':'.join([sid,pane,pid]), 'status':status}
    if re.search(r'waiting for approval|do you want to proceed',tail,re.I):
        info['attention'] = True
    return info

names = names_now()
if sys.argv[1]=='--close':
    name, identity = sys.argv[2:]
    if not re.fullmatch('prism-[a-f0-9]{12}',name) or name not in names:
        raise ValueError()
    if inspect(name) != {'identity':identity,'status':'running'}:
        raise ValueError()
    sid, pane, pid = identity.split(':')
    tm('kill-session','-t',sid)
    for _ in range(40):
        if not os.path.exists('/proc/'+pid):
            break
        time.sleep(.05)
    else:
        raise RuntimeError()
else:
    print(json.dumps({n:inspect(n) for n in sys.argv[1:] if n in names}))
"""

REMOVE = TMUX_NAMES + r"""
import pathlib, re, shutil, sys
name = sys.argv[1]
if not re.fullmatch('prism-[a-f0-9]{12}',name):
    raise ValueError()
if name in names_now():
    raise RuntimeError()
root = pathlib.Path.home()/'.claude'/'prism'
path = root/name
if root.is_symlink() or path.is_symlink() or not shutil.rmtree.avoids_symlink_attacks:
    raise ValueError()
if path.exists():
    shutil.rmtree(path)
"""


class Sessions:
    def __init__(self, main):
        self.main = main
        self.path = main.store.log_path.parent / "sessions.json"
        self.names = {"main": "主会话"}
        self.runtimes = {"main": main}
        self.lock = threading.RLock()
        self._uses = {}
        self._deletes = {}
        self._until = 0
        self._live = None
        self._started = time.time()
        if self.path.exists():
            for key, name in json.loads(self.path.read_text()).items():
                if key == "main":
                    self.names[key] = name
                elif KEY.fullmatch(key) and key != main.dispatcher.tmux_session:
                    self.names[key] = name
                    self._open(key)

    def _save(self, exclude=None):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({k:v for k,v in self.names.items() if k != exclude}, ensure_ascii=False))
        tmp.chmod(0o600)
        os.replace(tmp, self.path)

    def _open(self, key):
        main = self.main
        log = self.path.parent / "sessions" / key / "mirror.jsonl"
        projects = main.projects_dir.parent / "prism" / key / "projects"
        prefs = log.with_name("state.json")
        languages = json.loads(prefs.read_text()) if prefs.is_file() else {}
        rt = type(main)(main.profile_name, projects, log, main.translator,
                        type(main.dispatcher)(main.dispatcher.container, key),
                        sandbox_language=languages.get("sandbox_language", main.sandbox_language),
                        mirror_language=languages.get("mirror_language", main.mirror_language),
                        token=main.token, logs_dir=main.logs_dir, **main.watch_options)
        main._children.add(rt)
        self.runtimes[key] = rt
        rt.start()

    def get(self, key):
        with self.lock:
            if key not in self.runtimes:
                raise ValueError("会话不存在，请重新选择")
            return self.runtimes[key]

    def _probe(self, fresh=False):
        """Only lifecycle operations require a fresh, successful sandbox read."""
        if not fresh and time.monotonic() < self._until:
            return self._live
        names = [r.dispatcher.tmux_session for r in self.runtimes.values()]
        try:
            raw = self._sandbox(PROBE, *names)
            live = json.loads(raw)
            if not isinstance(live, dict):
                raise ValueError("无效状态")
            self._live = live
        except (ValueError, RuntimeError):
            self._live = None
        self._until = time.monotonic() + 1.5
        return self._live

    def _sandbox(self, script, *args):
        try:
            result = subprocess.run(
                ["docker", "exec", self.main.dispatcher.container, "/usr/local/bin/enter-dev",
                 "python3", "-c", script, *args], capture_output=True, text=True, timeout=12,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("沙箱未响应，无法确认会话状态") from exc
        if result.returncode:
            raise RuntimeError("无法确认沙箱操作结果，请刷新会话列表")
        return result.stdout

    def _state(self, key, live):
        rt = self.get(key)
        if self._uses.get(key) or rt.processing():
            return "busy"
        if live is None:
            return "unknown"
        return live.get(rt.dispatcher.tmux_session, {}).get("status", "closed")

    def _details(self, key):
        rt = self.get(key)
        path = rt.store.log_path.with_name("activity.json")
        try:
            meta = json.loads(path.read_text())
        except (OSError, ValueError):
            meta = {}
        rows = rt.store.recent(500)
        last = rows[-1].get("ts", 0) if rows else 0
        unread = sum(row.get("kind") == "model_final" and row.get("ts", 0) > meta.get("seen", self._started)
                     for row in rows)
        final = next((row for row in reversed(rows) if row.get("kind")=="model_final"), {})
        return {"last": last, "pinned": bool(meta.get("pinned")), "unread": unread,
                "reply": final.get("id"), "failed": final.get("status")=="error",
                "attention": (self._live or {}).get(rt.dispatcher.tmux_session,{}).get("attention",False)}

    def _activity(self, key, data):
        path = self.get(key).store.log_path.with_name("activity.json")
        try:
            meta = json.loads(path.read_text())
        except (OSError, ValueError):
            meta = {}
        if data["op"] == "pin":
            meta["pinned"] = bool(data.get("pinned"))
        else:
            meta["seen"] = self._details(key)["last"]
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(meta))
        tmp.chmod(0o600)
        os.replace(tmp, path)
        return {"id": key}

    def items(self):
        with self.lock:
            live = self._probe()
            return [{"id": k, "name": v, "status": self._state(k, live), "protected": k == "main",
                     **self._details(k)}
                    for k, v in self.names.items()]

    @contextmanager
    def using(self, key, runtime):
        # Do not keep a global lock across slow translations or delivery.
        with self.lock:
            if runtime is not self.get(key) or runtime._stop.is_set():
                raise ValueError("会话已失效")
            self._uses[key] = self._uses.get(key, 0) + 1
        try:
            yield
        finally:
            with self.lock:
                self._uses[key] -= 1

    def ensure(self, key, launch):
        with self.lock:
            rt = self.get(key)
            self._until = 0
            self._deletes.pop(key, None)
            return rt.dispatcher.ensure_tmux(launch_claude=launch or key != "main")

    def _manage(self, key, data):
        op = data["op"]
        rt = self.get(key)
        if (key == "main" or not KEY.fullmatch(key) or rt.dispatcher.tmux_session != key
                or key == self.main.dispatcher.tmux_session):
            raise ValueError("主会话受保护，不能关闭或删除")
        live = self._probe(fresh=True)
        state = self._state(key, live)
        if state == "unknown":
            raise ValueError("无法确认会话状态，请刷新后重试")
        if state == "busy":
            raise ValueError("会话正在处理任务或翻译，请稍后再试")
        if op == "restore":
            if state == "closed":
                self.ensure(key, True)
                if self._state(key, self._probe(fresh=True)) not in ("running", "busy"):
                    raise RuntimeError("未能启动会话，请检查沙箱")
            return {"id": key, "name": self.names[key]}
        if op == "close":
            if state == "running":
                self._until = 0
                # Recheck the exact tmux ID and pane PID inside the container.
                self._sandbox(PROBE, "--close", key, live[key]["identity"])
                rt.dispatcher._invalidate_cache()
                if self._state(key, self._probe(fresh=True)) != "closed":
                    raise RuntimeError("尚未确认会话已关闭")
            return {"id": key, "status": "closed"}
        if state != "closed":
            raise ValueError("请先关闭会话，再删除历史")
        if op == "prepare_delete":
            challenge = secrets.token_hex(16)
            self._deletes[key] = (challenge, time.monotonic() + 90)
            return {"id": key, "name": self.names[key], "challenge": challenge}
        expected, expires = self._deletes.pop(key, ("", 0))
        if (not expected or time.monotonic() >= expires or data.get("name") != self.names[key]
                or data.get("challenge") != expected):
            raise ValueError("确认名称不符或确认已失效，请重新操作")
        self._delete(key, rt)
        return {"id": key, "deleted": True}

    def _delete(self, key, rt):
        # Only the host-owned directory is removed on the host. Never traverse
        # the bind-mounted, sandbox-controlled Claude tree with host privileges.
        root = self.path.parent / "sessions"
        logs = root / key
        if root.is_symlink() or logs.is_symlink() or logs != rt.store.log_path.parent:
            raise ValueError("会话目录异常，已拒绝删除")
        rt.stop()
        for worker in rt._threads:
            worker.join(timeout=2)
        if any(worker.is_alive() for worker in rt._threads):
            rt._stop.clear()
            raise RuntimeError("会话仍在收尾，请稍后重试")
        try:
            self._sandbox(REMOVE, key)
            if logs.exists():
                shutil.rmtree(logs)
            self._save(exclude=key)
        except (OSError, RuntimeError) as exc:
            rt._stop.clear()
            rt.start()
            raise RuntimeError("记录清理未完成，请重试") from exc
        self.main._children.discard(rt)
        del self.runtimes[key], self.names[key]
        self._uses.pop(key, None)
        self._deletes.pop(key, None)
        self._until = 0

    def update(self, key, data):
        name = str(data.get("name") or "").strip()
        op = data.get("op")
        with self.lock:
            self.get(key)
            if op in ("pin", "read"):
                return self._activity(key, data)
            if op in ("close", "restore", "prepare_delete", "delete"):
                return self._manage(key, data)
            if op not in ("new", "rename") or not re.fullmatch(r"[\w -]{1,24}", name):
                raise ValueError("会话名限 1–24 个文字、数字、空格、短横线或下划线")
            if name in self.names.values():
                raise ValueError("会话名称已存在")
            if op == "new":
                if len(self.names) >= 9:
                    raise ValueError("会话数量已达上限")
                key = "prism-" + secrets.token_hex(6)
                while key in self.names or key == self.main.dispatcher.tmux_session:
                    key = "prism-" + secrets.token_hex(6)
                self._open(key)
            self._until = 0
            self._deletes.pop(key, None)
            self.names[key] = name
            self._save()
            return {"id": key, "name": name}


def validate_png(data):
    if len(data) > MAX_IMAGE or not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("仅支持 8 MiB 以内的 PNG 截图")
    pos, pixels = 8, False
    while pos + 12 <= len(data):
        size, kind = struct.unpack_from(">I4s", data, pos)
        end = pos + 8 + size
        if end + 4 > len(data) or zlib.crc32(data[pos+4:end]) != struct.unpack_from(">I", data, end)[0]:
            break
        if pos == 8:
            if kind != b"IHDR" or size != 13:
                break
            w, h = struct.unpack_from(">II", data, pos + 8)
            if not (w and h and w*h <= 40000000):
                break
        if kind == b"IDAT" and size:
            pixels = True
        pos = end + 4
        if kind == b"IEND" and not size and pos == len(data) and pixels:
            return
    raise ValueError("截图格式或尺寸无效")


class Images:
    def __init__(self):
        self.cache = {}
        self.lock = threading.Lock()

    def add(self, encoded):
        data = base64.b64decode(encoded, validate=True)
        validate_png(data)
        key = secrets.token_hex(8)
        with self.lock:
            self._expire()
            if sum(len(v[1]) for v in self.cache.values()) + len(data) > 24 * 1024 * 1024:
                raise ValueError("暂存区已满，请稍后再试")
            self.cache[key] = time.monotonic() + 900, data
        return {"marker": f"[截图:{key}]"}

    def _expire(self):
        now = time.monotonic()
        self.cache = {k:v for k,v in self.cache.items() if v[0] > now}

    def expire(self):
        with self.lock:
            self._expire()

    def describe(self, text):
        with self.lock:
            self._expire()
            result = []
            for key in MARKER.findall(text)[:4]:
                if key not in self.cache:
                    result.append({"expired":True})
                    continue
                expiry, blob = self.cache[key]
                w,h = struct.unpack(">II",blob[16:24])
                result.append({"width":w,"height":h,"bytes":len(blob),
                               "seconds":max(0,int(expiry-time.monotonic())),
                               "ref":hashlib.sha256(blob).hexdigest()})
            return result

    def resolve(self, text):
        with self.lock:
            self._expire()
            keys = list(dict.fromkeys(MARKER.findall(text)))
            if len(keys) > 4 or any(k not in self.cache for k in keys):
                raise ValueError("截图已过期、来自其他会话或超过四张，请重新粘贴")
            return [self.cache[k][1] for k in keys]

    @staticmethod
    def deliver(container, images):
        refs = []
        for data in images:
            # Exclusive random file, never interpolate a user path into a command.
            cmd = """import os,pathlib,sys,tempfile,time
root=pathlib.Path('/tmp/prism-paste')
root.mkdir(mode=0o700,exist_ok=True)
if root.is_symlink(): sys.exit(1)
for p in root.glob('clip-*.png'):
    if p.lstat().st_mtime < time.time()-86400: p.unlink(missing_ok=True)
with tempfile.NamedTemporaryFile(dir=root,prefix='clip-',suffix='.png',delete=False) as f:
    f.write(sys.stdin.buffer.read())
print(pathlib.Path(f.name).name)"""
            r = subprocess.run(["docker","exec","-i",container,"/usr/local/bin/enter-dev",
                                "python3","-c",cmd],input=data,capture_output=True,timeout=20)
            name = r.stdout.strip().decode("ascii")
            if r.returncode or not re.fullmatch(r"clip-[\w-]+\.png", name):
                raise RuntimeError("截图写入失败，未发送")
            refs.append("@/tmp/prism-paste/" + name)
        return " ".join(refs)
