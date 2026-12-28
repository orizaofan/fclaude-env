"""Local terminal controls for Prism. No shell, network or third-party dependencies."""
from __future__ import annotations

import codecs
from contextlib import contextmanager
import json
import os
import select
import subprocess
from concurrent.futures import ThreadPoolExecutor
import shutil
import sys
import tempfile
import termios
import time
import tty

from prism_sessions import MARKER


def save(path, data):
    """Write only inside an existing session directory, never revive deleted sessions."""
    if not data:
        path.unlink(missing_ok=True)
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
        tmp.write(json.dumps(data, ensure_ascii=False).encode())
    try:
        os.replace(tmp.name, path)
    finally:
        if os.path.exists(tmp.name):
            os.unlink(tmp.name)


def load(path):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


@contextmanager
def raw():
    old = termios.tcgetattr(0)
    try:
        tty.setraw(0, termios.TCSANOW)
        print("\033[?2004h", end="", flush=True)
        yield
    finally:
        termios.tcsetattr(0, termios.TCSANOW, old)
        print("\033[?2004l", end="", flush=True)


def key():
    def byte():
        b = os.read(0, 1)
        if not b:
            raise EOFError
        return b
    seq = byte()
    if seq == b"\x1b":
        if not select.select([0], [], [], .06)[0]:
            return "\x1b"
        seq += byte()
        if seq[-1:] in (b"[", b"O"):
            while len(seq) < 32:
                seq += byte()
                if 64 <= seq[-1] <= 126:
                    break
        if seq == b"\033[200~":
            data = bytearray()
            while not data.endswith(b"\033[201~"):
                data.extend(byte())
            return ("paste", data[:-6].decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n"))
        return seq.decode(errors="ignore").replace("\033O", "\033[")
    decoder = codecs.getincrementaldecoder("utf8")("replace")
    result = decoder.decode(seq)
    while not result:
        result = decoder.decode(byte())
    return result


def elapsed(ts):
    if not ts:
        return "暂无记录"
    seconds = max(0, int(time.time()-ts))
    for step, unit in [(86400, "天"), (3600, "小时"), (60, "分钟")]:
        if seconds >= step:
            return f"{seconds//step} {unit}前"
    return "刚刚"


def picker(items, current):
    from terminal_mirror import clip_cells
    ordered = sorted(enumerate(items, 1), key=lambda pair: (not pair[1].get("pinned"), pair[0]))
    pos = next((i for i, (_, row) in enumerate(ordered) if row["id"] == current), 0)
    query = ""
    searching = False
    labels = dict(running="运行中", closed="已关闭", busy="处理中", unknown="未知")
    with raw():
        while True:
            width, height = shutil.get_terminal_size()
            filtered = [(i, r) for i, r in ordered if query.casefold() in r["name"].casefold()]
            pos = min(max(0, pos), max(0, len(filtered)-1))
            view = ["  棱镜 · 会话    / 搜索  " + query, ""]
            start = max(0, pos-max(1, height-6))
            for i, (num, row) in enumerate(filtered[start:], start):
                mark = ("★" if row.get("pinned") else " ") + ("●" if row["id"] == current else " ")
                count = row.get("unread", 0)
                label = ("等待授权" if row.get("attention") else "翻译失败" if row.get("failed") else labels[row["status"]]) + (" · 保护" if row["protected"] else "")
                if count:
                    label += f" · {count} 未读"
                name = clip_cells(row["name"], max(8, width-45))
                line = f" {mark} {num}  {name}   {label}   {elapsed(row.get('last'))}"
                view.append(("\033[7m" if i == pos else "") + clip_cells(line, width-1) + "\033[0m")
            view += ["", " ↑↓ 选择  编号切换  Enter 进入  N 新建  R 改名  P 置顶",
                     " C 关闭  O 恢复  D 删除  Esc 返回"]
            print("\033[H\033[2J" + "\r\n".join(view[:height]), end="", flush=True)
            k = key()
            if k in ("\x03", "\x1b"):
                return ""
            if k in ("\033[A", "\033[B"):
                pos += 1 if k.endswith("B") else -1
            elif k == "\r" and filtered:
                return ":switch " + str(filtered[pos][0])
            elif k in ("\x7f", "\b"):
                query, pos = query[:-1], 0
                searching = bool(query)
            elif k == "/" and not searching:
                searching = True
            elif searching and isinstance(k, str) and k.isprintable():
                query += k
                pos = 0
            elif k in list("123456789") and int(k) <= len(items):
                return ":switch " + k
            elif isinstance(k, str) and k.lower() == "n":
                return ":new"
            elif filtered and isinstance(k, str):
                op = {"c":"close", "d":"delete", "o":"restore", "r":"rename_at", "p":"pin"}.get(k.lower())
                if op:
                    return f":{op} {filtered[pos][0]}"


def rows_for(text, cursor, width):
    from terminal_mirror import cells
    rows, used, point = [""], 0, (0, 0)
    for index, ch in enumerate(text):
        size = cells(ch)
        if ch != "\n" and used + size > width:
            rows.append("")
            used = 0
        if index == cursor:
            point = len(rows)-1, used
        if ch == "\n":
            rows.append("")
            used = 0
        else:
            rows[-1] += ch
            used += size
    return rows, point if cursor < len(text) else (len(rows)-1, used)


def zoom(enable):
    pane = os.environ.get("TMUX_PANE")
    if not pane:
        return
    state = subprocess.run(["tmux","display-message","-p","-t",pane,"#{window_zoomed_flag}"],
                           text=True, capture_output=True)
    if state.returncode == 0 and state.stdout.strip() == ("0" if enable else "1"):
        subprocess.run(["tmux","resize-pane","-Z","-t",pane],capture_output=True)
        if not enable:
            from studio_terminal import reflow
            reflow(None, pane)


@contextmanager
def expanded():
    zoom(True)
    print("\033[?1049h\033[?25l", end="", flush=True)
    try:
        yield
    finally:
        print("\033[?25h\033[?1049l", end="", flush=True)
        zoom(False)


def draw(title, rows, footer, pos=0):
    from terminal_mirror import clip_cells
    w,h = shutil.get_terminal_size()
    limit = max(1,h-3)
    pos = max(0,min(pos,len(rows)-limit))
    body = [clip_cells(s,w-1) for s in rows[pos:pos+limit]]
    label = f" {title}    {min(pos+1,len(rows))}–{pos+len(body)} / {len(rows)}"
    print("\033[H\033[2J\033[7m"+clip_cells(label,w-1)+"\033[0m\r\n"+
          "\r\n".join(body)+f"\033[{h};1H"+clip_cells(footer,w-1),end="",flush=True)
    return pos


def read_key():
    # Repaint on resize even while no key is pressed.
    return key() if select.select([0],[],[],.5)[0] else None


def scroll(pos, k):
    page = max(1,shutil.get_terminal_size().lines-4)
    return pos+{"\033[A":-1,"\033[B":1,"\033[5~":-page,"\033[6~":page,
                " " : page, "\033[H":-10**7,"\033[F":10**7}.get(k,0)


def help_view(text):
    from studio_terminal import clean
    with raw():
        pos = 0
        while True:
            w = shutil.get_terminal_size().columns
            pos = draw("棱镜 · 快捷键",rows_for(clean(text).strip(),0,w-2)[0],
                       "↑ ↓ 翻阅    Esc / 回车关闭",pos)
            k = read_key()
            if k in ("\x1b","\r","\x03","q"):
                return
            pos = scroll(pos,k)


def review(draft, error=""):
    """No free-form input is ever returned to the send path."""
    from studio_terminal import clean
    offset, command, warning = 0, "", error
    blocked = bool(error or draft.get("request_id"))
    if blocked and not warning:
        warning = "上次投递未确认 · 核对后按 ^S 查询或重试"
    with expanded(), raw():
        termios.tcflush(0,termios.TCIFLUSH)
        while True:
            w = max(8,shutil.get_terminal_size().columns-3)
            source = clean(draft["text"])
            target = clean(draft.get("translated_text") or "")
            rows = ["", "  原文", *rows_for(source,0,w)[0], "", "  译文 · "+clean(str(draft.get("sandbox_language","")))]
            divider = len(rows)-1
            rows.extend(rows_for(target,0,w)[0] if target else ["等待翻译"])
            footer = command or warning or "Enter 发送  ^E 原文  ^O 译文  Tab 跳转  ↑↓ 滚动  Esc 返回"
            offset = draw("棱镜 · 待确认",rows,footer,offset)
            k = read_key()
            if k is None:
                continue
            if k in ("\033","\x03"):
                return ":back"
            if k == "\x13":
                return ":send"
            if k == ":" and not command:
                command = ":"
            elif command:
                if k == "\r":
                    if command in (":edit",":tr",":send",":cancel"):
                        return command
                    command, warning, blocked = "", "未知命令 · ^E 修改或 ^S 明确发送", True
                elif k == "\x7f":
                    command = command[:-1]
                elif isinstance(k,str) and k.isprintable() and len(command)<12:
                    command += k
            elif k == "\x05":
                return ":edit"
            elif k == "\x0f" and target:
                return ":tr"
            elif isinstance(k, str) and k.isprintable() and target:
                # Keep the first character. Enter in this editor only saves the revision.
                return (":tr", k)
            elif k == "\r" and not blocked:
                return ":send"
            elif k == "\t":
                offset = 0 if offset else divider
            elif k in ("\033[A","\033[B","\033[5~","\033[6~","\033[H","\033[F"):
                offset = scroll(offset,k)
            else:
                warning, blocked = "未发送 · ^E 改原文  ^O 改译文  ^S 确认  Esc 返回", True


def visual_move(text, cursor, width, direction, goal):
    """Return the adjacent displayed line and keep the preferred cell column."""
    from terminal_mirror import cells
    rows,(line,x) = rows_for(text,cursor,width)
    goal = x if goal is None else goal
    if not 0 <= line+direction < len(rows):
        return None,goal
    at=0
    for part in rows[:line+direction]:
        at+=len(part)
        if text[at:at+1]=="\n":
            at+=1
    part=rows[line+direction]
    col=0
    for n,ch in enumerate(part):
        col+=cells(ch)
        if col>goal:
            return at+n,goal
    end=at+len(part)
    if part and end<len(text) and text[end]!="\n":
        end-=1
    return end,goal


class Uploads:
    """Only the composer owns attachment text. Work completes in paste order."""
    def __init__(self, upload):
        self.upload = upload
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.pending = []
        self.message = ""

    def add(self, text):
        if len(self.pending) + len(MARKER.findall(text)) >= 4:
            self.message = "每条最多四张截图"
            return
        self.message = ""
        self.pending.append(self.executor.submit(self.upload))

    def drain(self, text):
        while self.pending and self.pending[0].done():
            try:
                marker = self.pending.pop(0).result()
                if not MARKER.fullmatch(marker):
                    raise ValueError()
                if len(MARKER.findall(text)) >= 4:
                    self.message = "每条最多四张截图"
                    continue
                text += marker + " "
                self.message = "截图已添加 · ^P 管理"
            except (ValueError, KeyError, OSError, subprocess.SubprocessError):
                self.message = "截图暂存失败 · 请从 Mac 重新复制并按 ^V"
        return text

    def status(self):
        if self.pending:
            return f"正在暂存 {len(self.pending)} 张截图 · 完成前不会发送"
        return self.message

    def close(self):
        self.executor.shutdown(wait=False, cancel_futures=True)


def edit(initial,persist,resize,history,hint="",fullscreen=False):
    try:
        from studio_terminal import paste_image
        uploads = Uploads(paste_image)
        try:
            return _edit(initial,persist,resize,history,hint,fullscreen,uploads)
        finally:
            uploads.close()
    finally:
        zoom(False)


def _edit(initial,persist,resize,history,hint,fullscreen,uploads):
    from terminal_mirror import clip_cells
    from studio_terminal import clean
    text = clean(initial).expandtabs(4)
    cur, undo, redo = len(text), [], []
    hpos, previous = len(history), text
    search = None
    last_height = None
    pasted = False
    goal = None
    search_rows = []
    if fullscreen:
        zoom(True)
    with raw():
        while True:
            width, height = shutil.get_terminal_size()
            updated = uploads.drain(text)
            if updated != text:
                undo.append((text, cur))
                redo.clear()
                if cur == len(text):
                    cur = len(updated)
                text = updated
                persist(text)
            display=text
            caret=cur
            tokens = list(MARKER.finditer(text))
            for n,m in reversed(list(enumerate(tokens,1))):
                tag=f"[图 {n}]"
                display=display[:m.start()]+tag+display[m.end():]
                if cur>=m.end():
                    caret-=len(m.group())-len(tag)
            rows, (y,x) = rows_for(display, caret, max(5, width-5))
            shots = len(MARKER.findall(text))
            want = min(7,max(4,len(rows)+2))
            if not fullscreen and want != last_height:
                resize(want)
                last_height = want
                width, height = shutil.get_terminal_size()
            visible = max(1, min(len(rows), height-1))
            start = max(0,min(y-visible//2,len(rows)-visible))
            tips = hint or "Enter 发送  ^J 换行  ^O 预览  ^Z 撤销  ^Y 重做"
            if fullscreen:
                tips = "全屏编辑 · "+(hint or "Enter 预览  ^J 换行  Esc 返回")+" · "+str(len(text))+" 字"
            elif not hint:
                tips = "Enter 发送  ^J 换行  ^O 预览  ^E 全屏  ^K 命令"
            if shots:
                tips = f"截图 {shots}/4 · ^P 管理预览 · ^X 移除 · " + tips
            if uploads.status():
                tips = uploads.status()
            if search is not None:
                tips = "搜索历史 · " + search + "   Enter 取回  Esc 退出"
            frame = ["\033[90m" + clip_cells(tips, width-1) + "\033[0m"]
            frame += [("❯ " if not i else "  ") + rows[i] for i in range(start, start+visible)]
            up = visible-1-(y-start)
            prefix = "\033[H\033[J"
            print(prefix + "\r\n".join(frame) + ("\033[%dA" % up if up else "") +
                  f"\r\033[{x+2}C", end="", flush=True)
            if uploads.pending and not select.select([0], [], [], .12)[0]:
                continue
            if not uploads.pending and not select.select([0], [], [], 1)[0]:
                while shutil.get_terminal_size() == (width, height) and not select.select([0], [], [], .5)[0]:
                    pass
                continue
            k = key()
            old = (text, cur)
            if not hint.startswith(("修改译文", "修改原文", "已返回原文")):
                hint = ""
            uploads.message = ""
            if k == "\x16":
                if hint.startswith("修改译文") or search is not None:
                    uploads.message = "请返回原文输入区再添加截图"
                else:
                    uploads.add(text)
                continue
            if uploads.pending and k in ("\r", "\x0f", "\x12", "\033[A", "\033[B"):
                continue
            if k not in ("\033[A","\033[B"):
                goal = None
            if search is not None:
                if k in ("\r", "\033", "\x03"):
                    search = None
                    if k != "\r" or not search_rows:
                        text,cur = search_original
                    else:
                        undo.append(search_original)
                        redo.clear()
                        persist(text)
                    continue
                if k in ("\033[A","\033[B","\x12") and search_rows:
                    found = (found+(-1 if k=="\033[B" else 1)) % len(search_rows)
                else:
                    if k == "\x7f":
                        search = search[:-1]
                    elif isinstance(k,str) and k.isprintable():
                        search += k
                    else:
                        continue
                    found = 0
                    search_rows = [h for h in reversed(history) if search.casefold() in h.casefold()]
                text = search_rows[found] if search_rows else "未找到历史记录"
                cur = len(text)
                continue
            elif k == "\x12":
                search_original, search, search_rows = old, "", []
            elif k == "\033" and fullscreen and hint.startswith("修改译文"):
                raise KeyboardInterrupt
            elif k == "\x05" or (k=="\033" and fullscreen):
                fullscreen = not fullscreen
                zoom(fullscreen)
                last_height = None
                print("\033[H\033[J",end="",flush=True)
                continue
            elif k == "\x10":
                if hint.startswith("修改译文"):
                    uploads.message = "请返回原文输入区管理截图"
                    continue
                text = manage_images(text, uploads, persist)
                cur = min(cur,len(text))
                if fullscreen:
                    zoom(True)
                last_height = None
            elif k in ("\r", "\x0f"):
                print("\r\n", end="", flush=True)
                return text, pasted or fullscreen or k == "\x0f"
            elif k == "\x03":
                raise KeyboardInterrupt
            elif k == "\x04" and not text:
                raise EOFError
            elif k == "\x1a" and undo:
                redo.append(old)
                text, cur = undo.pop()
            elif k == "\x19" and redo:
                undo.append(old)
                text, cur = redo.pop()
            elif k in ("\033[A", "\033[B"):
                step = -1 if k.endswith("A") else 1
                target,goal = visual_move(display,caret,max(5,width-5),step,goal)
                if target is not None:
                    # Map collapsed attachment labels back to complete marker boundaries.
                    cur=target
                    for n,m in enumerate(tokens,1):
                        if cur > m.start():
                            cur=max(m.end(),cur+len(m.group())-len(f"[图 {n}]"))
                elif (len(rows)==1 or hpos != len(history)) and history:
                    if hpos == len(history):
                        previous = text
                    hpos = max(0,min(len(history),hpos+step))
                    text = previous if hpos == len(history) else history[hpos]
                    cur = len(text)
                    continue
            elif k in ("\033[D", "\033[C"):
                cur = max(0,min(len(text),cur+(-1 if k.endswith("D") else 1)))
            elif k in ("\033[H", "\x01"):
                cur = text.rfind("\n", 0, cur)+1
            elif k == "\033[F":
                cur = text.find("\n", cur) if "\n" in text[cur:] else len(text)
            elif k in ("\x7f","\x08") and cur:
                start = next((m.start() for m in MARKER.finditer(text) if m.end()==cur),cur-1)
                text, cur = text[:start]+text[cur:], start
            elif k in ("\033[3~","\x04"):
                marker=MARKER.match(text,cur)
                text = text[:cur]+text[marker.end() if marker else cur+1:]
            elif k == "\x15":
                text, cur = text[cur:], 0
            elif k == "\x0b":
                text = text[:cur]
            elif k == "\x02" and shots>1:
                tokens = MARKER.findall(text)
                rotated = iter(tokens[1:]+tokens[:1])
                text = MARKER.sub(lambda _: "[截图:"+next(rotated)+"]", text)
            elif k == "\x18" and shots:
                m = list(MARKER.finditer(text))[-1]
                text = text[:m.start()]+text[m.end():]
                cur = min(cur,len(text))
            else:
                if isinstance(k, tuple):
                    pasted = True
                    insert = clean(k[1]).expandtabs(4)
                elif k in ("\n", "\033\r", "\033[13;2u"):
                    insert = "\n"
                elif k.isprintable():
                    insert = k
                else:
                    continue
                text = text[:cur]+insert+text[cur:]
                cur += len(insert)
            for m in MARKER.finditer(text):
                if m.start()<cur<m.end():
                    cur=m.start() if k=="\033[D" else m.end()
            if old[0] != text:
                if not text:
                    pasted = False
                if k not in ("\x1a", "\x19"):
                    undo.append(old)
                    del undo[:-60]
                    redo.clear()
                persist(text)

def host_reply(packet, timeout=4):
    import socket
    from studio_terminal import _mac_socket
    path = _mac_socket()
    if path:
        try:
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as client:
                client.settimeout(timeout)
                client.connect(str(path))
                client.sendall(packet)
                with client.makefile("rb") as reply:
                    return reply.read(2)
        except TimeoutError:
            return b"TO"
        except OSError:
            pass
    return b""


def host_event(packet):
    return host_reply(packet) == b"OK"


def notification_test():
    payload = b"Prism\ntest"
    reply = host_reply(b"NOTE" + len(payload).to_bytes(2, "big") + payload, 48)
    return {
        b"OK": "已进入通知中心 · 横幅显示取决于专注模式",
        b"NO": "请在系统设置 → 通知 → Prism 中允许通知",
        b"QU": "已提交 macOS，尚未确认显示",
        b"TO": "等待授权超时，请检查 Prism 的通知权限",
        b"ER": "通知组件不可用，请检查 Mac 开发者工具及通知权限",
    }.get(reply, "未连接 Mac 通知组件，请重新打开棱镜终端")


def manage_images(text, uploads=None, persist=None):
    from fclaude import _airlock_api_request as api
    pos, message = 0, ""
    markers, info = [], []
    stamp = time.monotonic()
    with expanded(), raw():
        while True:
            if uploads:
                updated = uploads.drain(text)
                if updated != text:
                    text = updated
                    persist(text)
            active = [m.group() for m in MARKER.finditer(text)]
            if markers != active:
                markers = active
                try:
                    info=api("POST","/api/image-info",{"markers":"".join(markers)})["items"]
                except (OSError,ValueError,KeyError):
                    info=[]
                info.extend([{"expired":True}]*(len(markers)-len(info)))
                stamp=time.monotonic()
            lines=[""]
            for n,item in enumerate(info):
                prefix="  › " if n==pos else "    "
                left=int(item.get("seconds",0)-(time.monotonic()-stamp))
                detail="已过期或不可用，请重新粘贴" if left<=0 else (
                    f"{item['width']}×{item['height']}   {(item['bytes']+1023)//1024} KiB   剩余 {left//60}分{left%60}秒")
                lines.append(prefix+f"截图 {n+1}    "+detail)
            if uploads and uploads.pending:
                lines.append("  " + uploads.status())
            elif not info:
                lines.append("  暂无截图 · Ctrl+V 添加")
            draw("截图附件",lines,message or "↑↓ 选择  ←→ 排序  Enter Mac 预览  D 删除  Esc 返回")
            k=read_key()
            if k in ("\x03","\033","q"):
                return text
            if uploads and k=="\x16":
                uploads.add(text)
                continue
            if uploads and uploads.message and not info:
                message = uploads.message
            if not info or not k:
                continue
            message=""
            if k in ("\033[A","\033[B"):
                pos=(pos+(-1 if k.endswith("A") else 1))%len(info)
            elif k=="\r":
                ref=info[pos].get("ref")
                message="请在 Mac 查看" if ref and host_event(b"SHOW"+ref.encode()) else "预览不可用 · 请用 Mac 启动器粘贴截图"
            elif k in ("d","D","\x7f"):
                m=list(MARKER.finditer(text))[pos]
                text=text[:m.start()]+text[m.end():]
                if uploads:
                    uploads.message = ""
                markers.pop(pos)
                info.pop(pos)
                pos=max(0,min(pos,len(info)-1))
            elif k in ("\033[D","\033[C"):
                new=pos+(-1 if k.endswith("D") else 1)
                if 0<=new<len(info):
                    for values in (info,markers):
                        values[pos],values[new]=values[new],values[pos]
                    tokens=iter(markers)
                    text=MARKER.sub(lambda _:next(tokens),text)
                    pos=new
            if persist and k in ("d","D","\x7f","\033[D","\033[C"):
                persist(text)
