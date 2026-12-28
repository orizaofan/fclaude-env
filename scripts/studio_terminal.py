"""Native Claude Code and its read-only Chinese mirror above a shared composer."""
from __future__ import annotations

import atexit
import base64
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import textwrap
import time
import urllib.error

import prism_editor as editor
from prism_sessions import KEY, session_dir, session_key

HERE = Path(__file__).resolve().parent
AIRLOCK_DIR = session_dir(HERE.parent / ".runtime/airlock")
THEME_PATH = HERE.parent / ".runtime/airlock/terminal-theme"
MIRROR_LOG = AIRLOCK_DIR / "mirror.jsonl"
COMPOSER_HISTORY = AIRLOCK_DIR / "composer_history"
LAST_REPLY_MD = AIRLOCK_DIR / "last_reply.md"
DISALLOWED = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def clean(text: str) -> str:
    # A transcript is untrusted text. In particular, do not replay OSC/CSI.
    return DISALLOWED.sub("", text.replace("\r\n", "\n"))


def read_theme() -> str:
    try:
        value = THEME_PATH.read_text().strip()
    except OSError:
        return "default"
    return value if value in ("dark", "light") else "default"


def theme_color(code: str, theme: str) -> str:
    if theme != "light":
        return code
    prefix, _, color = code.rpartition(";")
    index = {"31": 124, "32": 22, "33": 130, "36": 25, "90": 240}.get(color)
    if index is None:
        return code
    return (prefix + ";" if prefix else "") + f"38;5;{index}"


def theme_styles(theme: str) -> dict[str, str]:
    # These options belong exclusively to the viewer's private outer tmux.
    if theme == "light":
        pane, bar = "fg=colour235,bg=colour231", "fg=colour237,bg=colour254"
        accent, border = "colour23", "colour244"
    elif theme == "dark":
        pane, bar = "fg=colour253,bg=colour233", "fg=colour252,bg=colour235"
        accent, border = "colour80", "colour245"
    else:
        pane = bar = "fg=default,bg=default"
        accent, border = "cyan", "colour244"
    bg = pane.split(",")[1]
    return {
        "window-style": pane, "window-active-style": pane,
        "status-style": bar, "message-style": bar,
        "pane-border-style": f"fg={border},{bg}",
        "pane-active-border-style": f"fg={accent},{bg}",
        "status-left": "#{?#{==:#{pane_id},#{@left}},#[bg=colour166 fg=white bold] 原生直输 ,#[bold] 棱镜 · 翻译 }",
        "mode-style": "fg=colour231,bg=colour25" if theme == "light" else "fg=black,bg=cyan",
    }


def apply_theme(run, theme: str) -> None:
    commands = []
    for option, value in theme_styles(theme).items():
        if commands:
            commands.append(";")
        commands.extend(["set-option", "-g", option, value])
    run(*commands)


def toggle_theme(value: str = "") -> None:
    if not value:
        value = "dark" if read_theme() == "light" else "light"
    if value not in ("light", "dark"):
        print("用法  :theme light / :theme dark")
        return
    # The mirror observes this preference too, including other open viewers.
    tmp = THEME_PATH.with_suffix("." + secrets.token_hex(6))
    _save_private_file(tmp, value + "\n")
    os.replace(tmp, THEME_PATH)


def ink(text: str, code: str) -> str:
    if not sys.stdout.isatty() or "NO_COLOR" in os.environ:
        return text
    code = theme_color(code, read_theme())
    return f"\033[{code}m{text}\033[0m"


def prose(value: str) -> str:
    # Wrap Latin prose at words. Let the terminal handle wide glyphs and code.
    value = clean(value)
    if not sys.stdout.isatty():
        return value
    columns = max(20, shutil.get_terminal_size().columns - 1)
    result = []
    fenced = False
    for line in value.split("\n"):
        if line.lstrip().startswith(("```", "~~~")):
            fenced = not fenced
        if not fenced and line.isascii() and line[:1].isalpha() and len(line) > columns:
            line = textwrap.fill(line, width=columns, break_long_words=False, break_on_hyphens=False)
        result.append(line)
    return "\n".join(result)


def format_turn(obj: dict, raw: bool = False) -> str:
    if raw:
        return json.dumps(obj, ensure_ascii=False)
    stamp = time.strftime("%H:%M", time.localtime(float(obj.get("ts") or time.time())))
    inbound = obj.get("kind") == "user_inbound"
    source = prose(obj.get("original_text") or "")
    target = prose(obj.get("translated_text") or "")
    title, color = ("你", "1;36") if inbound else ("Claude", "1;33")
    label = "已发送" if inbound else "译文"
    if inbound and obj.get("passthrough"):
        label = "直通"
    if (obj.get("dispatch") or {}).get("mode") == "preview_only":
        label = "预览"
    header = ink(title, color) + ink(f"  {stamp}", "90")
    if inbound and obj.get("passthrough") and source == target:
        return f"\n{header}  {label}\n{source}"
    if not target:
        return f"\n{header}\n{source}\n" + ink("未获得译文，已保留原文", "33")
    return f"\n{header}\n{source}\n" + ink(label, "1;32") + "\n" + target


def readable_translation(record):
    """Unwrap a JSON-encoded multiline translation without changing the log."""
    text = record.get("translated_text") or ""
    source = record.get("original_text") or ""
    if ("\n\n" in source and text.startswith('"') and "\\n\\n" in text and "\n" not in text):
        try:
            decoded = json.loads(text)
        except ValueError:
            return text
        if (isinstance(decoded, str) and decoded.count("\n\n") == source.count("\n\n")
                and not re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", decoded)):
            return decoded
    return text


def read_latest_replies(log_path: Path = MIRROR_LOG, limit: int = 10) -> list[dict]:
    """Read recent final model outputs from mirror.jsonl (read-only)."""
    if not log_path.is_file():
        return []
    out: list[dict] = []
    try:
        for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("kind") == "model_final":
                out.append(dict(obj, translated_text=readable_translation(obj)))
    except OSError:
        return []
    return out[-limit:]


def render_reader_view(records: list[dict], width: int = 92) -> str:
    """Format full, untruncated translated replies for the F8 popup reader."""
    if not records:
        return "\n  暂无已完成的模型最终译文记录。等待 Claude 完成回复后按 F8 随时查看完整译文。\n"
    bar = "─" * max(30, min(width - 2, 100))
    theme = read_theme()
    def style(text, code):
        return f"\033[{theme_color(code, theme)}m{text}\033[0m"

    sections: list[str] = []
    for idx, rec in enumerate(records, 1):
        ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(rec.get("ts") or time.time())))
        skipped = int(rec.get("tool_steps_skipped") or 0)
        lat = rec.get("latency_sec", "?")
        tlang = clean(str(rec.get("target_lang") or "zh-CN"))
        re_tag = " · 重译" if rec.get("retranslated_of") else ""
        head = f"[{idx}/{len(records)}] {ts} · 完整译文 ({tlang}{re_tag}) · 跳过 {skipped} 步工具 · {lat}s"
        if rec.get("status") != "ok":
            err = clean(str(rec.get("error") or "翻译未完成"))
            body = f"[翻译异常: {err}]\n\n" + clean(str(rec.get("original_text") or ""))
        else:
            body = clean(str(rec.get("translated_text") or ""))
        # Light Markdown accenting for terminal legibility without breaking code/math
        styled_lines: list[str] = []
        in_code = False
        for line in body.splitlines():
            if line.lstrip().startswith(("```", "~~~")):
                in_code = not in_code
                styled_lines.append(style(line, "90"))
            elif in_code:
                styled_lines.append(style(line, "36"))
            elif line.startswith(("# ", "## ", "### ")):
                styled_lines.append(style(line, "1;33"))
            else:
                styled_lines.append(line)
        sections.append("\n".join([style(head, "1;32"), style(bar, "90"), *styled_lines]))
    return "\n\n\n".join(sections) + "\n"


def visible_index(records, lines):
    """Prefer the closest distinctive original/translation to the viewport centre."""
    from terminal_mirror import key, plain_headings
    texts = [(key(plain_headings(r.get("original_text") or "")),
              key(plain_headings(r.get("translated_text") or ""))) for r in records]
    for i in sorted(range(len(lines)), key=lambda n: abs(n-len(lines)//2)):
        part = key(lines[i].lstrip(" ●⏺"))
        if not part:
            continue
        hits = [n for n, pair in enumerate(texts) if part in pair or
                (len(part) >= 12 and any(part in text for text in pair))]
        if len(hits) == 1:
            return hits[0]
    return None


def focused(records):
    if not os.environ.get("TMUX") or len(records) < 2:
        return None
    result = subprocess.run(["tmux","capture-pane","-p"],
                            text=True, capture_output=True)
    if not result.returncode and isinstance(result.stdout, str):
        pos = visible_index(records, result.stdout.splitlines())
        if pos is not None:
            return pos
    result = subprocess.run(["tmux","capture-pane","-p","-t","studio:0.0"],
                            text=True, capture_output=True)
    if not result.returncode and isinstance(result.stdout, str):
        return visible_index(records, result.stdout.splitlines())
    return None


def show_reader_popup() -> None:
    from terminal_mirror import clip_cells
    records = []
    for suffix in (".3", ".2", ".1", ""):
        records.extend(read_latest_replies(MIRROR_LOG.with_name(MIRROR_LOG.name+suffix), limit=10000))
    if not records or not os.isatty(0):
        print(render_reader_view(records))
        if os.isatty(0):
            input("按回车返回")
        return
    pos = focused(records)
    if pos is None:
        pos = len(records)-1
    offset, original, message = 0, False, ""
    while True:
        width, height = shutil.get_terminal_size()
        rec = records[pos]
        field = "original_text" if original or rec.get("status") != "ok" else "translated_text"
        rows, _ = editor.rows_for(clean(rec.get(field) or "").expandtabs(4), 0, max(2,width-2))
        page = max(1, height-3)
        offset = max(0,min(offset, len(rows)-page))
        title = f" 棱镜  {pos+1}/{len(records)} · {'原文' if field=='original_text' else '译文'}  {offset+1}/{len(rows)} 行"
        footer = message or "← → 上下篇  ↑ ↓ 滚动  Tab 原译  / 搜索  c 复制  q 返回"
        print("\033[H\033[2J\033[7m"+title+"\033[0m\n"+"\n".join(rows[offset:offset+page]),
              f"\033[{height};1H"+clip_cells(footer,width-1),end="",flush=True)
        with editor.raw():
            k = editor.key()
        message = ""
        if k in ("q","\x1b","\x03","\r"):
            break
        if k in ("\033[D","\033[C","p","n"):
            pos = max(0,min(len(records)-1,pos+(-1 if k in ("\033[D","p") else 1)))
            offset = 0
        elif k == "\t":
            original, offset = not original, 0
        elif k == "c":
            message = copy_reply(field=="original_text", rec)
        elif k == "/":
            term = input("\r\033[K搜索 › ").casefold()
            if term:
                match = next((i for i in [*range(pos,-1,-1),*range(len(records)-1,pos,-1)]
                              if term in (records[i].get(field) or "").casefold()), None)
                if match is None:
                    message = "没有匹配内容"
                else:
                    pos = match
                    value = records[pos][field]
                    offset = len(editor.rows_for(value[:value.casefold().find(term)],0,max(2,width-2))[0])-1
        elif isinstance(k,str):
            offset += {"\033[A":-1,"\033[B":1,"k":-1,"j":1," ":page,"\033[6~":page,"\033[5~":-page}.get(k,0)


def osc52_sequence(text: str, in_tmux: bool = False) -> str:
    """Build an explicit user-triggered OSC 52 clipboard sequence (capped at 100 KB)."""
    raw = text.encode("utf-8")[: 100 * 1024].decode("utf-8", "ignore").encode("utf-8")
    b64 = base64.b64encode(raw).decode("ascii")
    seq = f"\033]52;c;{b64}\007"
    if in_tmux:
        # DCS passthrough for modern tmux (when allow-passthrough is enabled)
        return f"\033Ptmux;\033{seq}\033\\"
    return seq


def _save_private_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(path, 0o600)


def _mac_socket() -> Path | None:
    name = os.environ.get("FCLAUDE_CLIP_SOCKET", "")
    if not re.fullmatch(r"/tmp/studio-copy-[a-f0-9]{32}", name):
        return None
    path = Path(name)
    try:
        info = path.lstat()
    except OSError:
        return None
    if stat.S_ISSOCK(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077:
        return path
    return None


def _copy_to_mac(data: bytes) -> bool:
    path = _mac_socket()
    if not path or len(data) > 4 * 1024 * 1024:
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(7)
            client.connect(str(path))
            client.sendall(len(data).to_bytes(4, "big") + data)
            with client.makefile("rb") as response:
                return response.read(2) == b"OK"
    except OSError:
        return False


def copy_reply(original: bool, record=None) -> str:
    if record is None:
        latest = read_latest_replies(MIRROR_LOG, limit=500)
        if not latest:
            return "暂无模型回复"
        pos = focused(latest)
        record = latest[pos if pos is not None else -1]
    field = "original_text" if original else "translated_text"
    content = clean(str(record.get(field) or ""))
    if not content or (not original and record.get("status") != "ok"):
        return "暂无译文，可按 F10 复制原文" if not original else "暂无原文"
    _save_private_file(LAST_REPLY_MD, content + "\n")
    kind = "原文" if original else "译文"
    data = content.encode("utf-8")
    mac = bool(os.environ.get("FCLAUDE_CLIP_SOCKET"))
    buffered = False
    if os.environ.get("TMUX"):
        # Use stdin so private replies never appear in command arguments.
        flags = [] if mac else ["-w"]
        result = subprocess.run(
            ["tmux", "load-buffer", *flags, "-b", "studio", "-"],
            input=data, capture_output=True,
        )
        buffered = result.returncode == 0
    if mac:
        if _copy_to_mac(data):
            return f"{kind}已复制到 Mac 剪贴板 · {len(content)} 字"
        saved = "tmux" if buffered else LAST_REPLY_MD.name
        return f"Mac 剪贴板未确认 · {kind}已保存到 {saved}"
    if buffered:
        return f"{kind}已复制到 tmux · {len(content)} 字 · 已请求同步剪贴板"
    if sys.stdout.isatty() and len(data) <= 100 * 1024:
        sys.stdout.write(osc52_sequence(content, in_tmux=bool(os.environ.get("TMUX"))))
        sys.stdout.flush()
        return f"已请求复制{kind} · {len(content)} 字"
    return f"{kind}已保存至 {LAST_REPLY_MD.name}"


def _set_composer_height(rows: int) -> None:
    if os.environ.get("TMUX") and os.environ.get("TMUX_PANE"):
        subprocess.run(
            ["tmux", "set-option", "-p", "-t", os.environ["TMUX_PANE"], "@input_rows", str(rows),
             ";", "resize-pane", "-t", os.environ["TMUX_PANE"], "-y", str(rows)],
            capture_output=True,
        )


def _load_composer_history(readline_mod: object) -> None:
    if not sys.stdin.isatty() or not COMPOSER_HISTORY.is_file():
        return
    try:
        readline_mod.read_history_file(str(COMPOSER_HISTORY))
        readline_mod.set_history_length(200)
    except Exception:
        pass


def _save_composer_history(readline_mod: object) -> None:
    if not sys.stdin.isatty() or (session_key() != "main" and not COMPOSER_HISTORY.parent.is_dir()):
        return
    try:
        COMPOSER_HISTORY.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(COMPOSER_HISTORY.parent, 0o700)
        readline_mod.set_history_length(200)
        readline_mod.write_history_file(str(COMPOSER_HISTORY))
        os.chmod(COMPOSER_HISTORY, 0o600)
    except Exception:
        pass


def paste_image():
    """Read one locally authorized PNG. The editor alone updates the draft."""
    from fclaude import _airlock_api_request as api
    sock = _mac_socket()
    if not sock:
        raise ValueError("请从 Mac 棱镜终端启动")
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(25)
        client.connect(str(sock))
        client.sendall(b"PNG!")
        with client.makefile("rb") as reply:
            size = int.from_bytes(reply.read(4), "big")
            if not 0 < size <= 8 * 1024 * 1024:
                raise ValueError("请复制不超过 8 MiB 的截图后按 Ctrl+V")
            image = reply.read(size)
            if len(image) != size:
                raise ValueError("截图传输中断")
    return api("POST", "/api/image", {"png": base64.b64encode(image).decode()})["marker"]


def choose_session(command=""):
    from fclaude import _airlock_api_request as api
    items = api("GET", "/api/sessions", session="main")["items"]
    current = session_key()
    if not command and os.isatty(0) and os.environ.get("TMUX"):
        command = editor.picker(items, current)
        print("\033[2J\033[H", end="")
        if not command:
            return
        if command == ":new":
            name = input("新会话名称 › ").strip()
            if not name:
                return
            command += " " + name
        elif command.startswith(":rename_at "):
            obj = items[int(command.split()[1])-1]
            name = input("重命名「" + obj["name"] + "」 › ").strip()
            if name:
                api("POST", "/api/sessions", {"op":"rename", "name":name}, session=obj["id"])
                if obj["id"] == current:
                    subprocess.run(["tmux","set-option","-p","-t","studio:0.0","@label","原文 · "+name])
            return
    if not command or command == ":sessions":
        labels = {"closed": "已关闭", "busy": "处理中", "running": "运行中", "unknown": "状态未知"}
        for i, item in enumerate(items, 1):
            label = labels[item["status"]] + (" · 受保护" if item["protected"] else "")
            print("●" if item["id"] == current else " ", i, label, " ", item["name"])
        if command:
            return
        print("编号切换  + 名称新建  = 名称改名  回车返回")
        command = input("c 编号关闭  r 编号恢复  d 编号删除 › ").strip()
        if not command:
            return
        actions = {"c": ":close", "r": ":restore", "d": ":delete"}
        action, _, arg = command.partition(" ")
        command = (":new " + command[1:] if command.startswith("+") else
                   ":rename " + command[1:] if command.startswith("=") else
                   actions[action] + " " + arg if action in actions else ":switch " + command)
    op, _, name = command.partition(" ")
    name = name.strip()
    if op in (":new", ":rename"):
        key = api("POST", "/api/sessions", {"name": name, "op": op[1:]})["id"]
        if op == ":rename":
            subprocess.run(["tmux", "set-option", "-p", "-t", "studio:0.0", "@label", "原文 · " + name])
            return
    else:
        item = next((s for i, s in enumerate(items, 1) if str(i) == name), None)
        if not name and op != ":switch":
            item = next((s for s in items if s["id"] == current), None)
        elif item is None:
            item = next((s for s in items if s["name"] == name), None)
        if not item:
            raise ValueError("会话不存在，使用 :sessions 查看列表")
        key, name = item["id"], item["name"]
        if op == ":pin":
            api("POST", "/api/sessions", {"op":"pin", "pinned":not item.get("pinned")}, session=key)
            return
        if op in (":close", ":restore", ":delete"):
            if item["protected"]:
                raise ValueError("主会话受保护")
            def manage(action, **kwargs):
                return api("POST", "/api/sessions", {"op": action, **kwargs}, session=key)
            if op == ":close":
                if item["status"] != "running":
                    raise ValueError("只能关闭运行中且空闲的会话")
                if input(f"关闭「{name}」并保留历史？输入 y 确认 › ").strip().lower() == "y":
                    manage("close")
                    print("已关闭，历史已保留")
                return
            if op == ":delete":
                if item["status"] != "closed":
                    raise ValueError("请先关闭会话，再删除历史")
                if input(f"永久删除「{name}」的对话、译文和输入历史？输入 y 继续 › ").strip().lower() != "y":
                    return
                ticket = manage("prepare_delete")
                if ticket["name"] != name or input(f"再次确认，完整输入「{name}」 › ") != name:
                    raise ValueError("名称不符，未删除")
                manage("delete", name=name, challenge=ticket["challenge"])
                print("已删除")
                if key == current:
                    subprocess.run(["tmux", "detach-client", "-s", "studio"])
                return
            manage("restore")
    if key != current or op == ":restore":
        subprocess.run(["tmux", "set-option", "-t", "studio", "@next_session", key,
                        ";", "detach-client", "-s", "studio"], check=True)


def native_view():
    from fclaude import SB_NAME
    from types import SimpleNamespace
    from studio_console import Viewer
    from prism_tty import relay, window_size
    view = Viewer(SimpleNamespace(container=SB_NAME, tmux_session=sys.argv[2]), window_size())
    try:
        os.set_blocking(view.master, True)
        relay(view.master, view.proc)
    finally:
        view.close()
    if KEY.fullmatch(sys.argv[2]):
        # Keep the layout and management commands usable after closing this pane.
        print("\033[?1049l\033[0m\033[2J\033[H会话已断开 · :restore 恢复 · Ctrl+T 管理", flush=True)
        while True:
            if not os.read(0, 1024):
                break


def compose() -> None:
    import readline
    from fclaude import _airlock_api_request as api

    readline.parse_and_bind("set enable-bracketed-paste on")
    readline.parse_and_bind('"\\C-r": reverse-search-history')
    _load_composer_history(readline)

    def read_line(prompt: str) -> str:
        line = input(prompt)
        # F4 detaches the client and tears down the outer tmux server.
        # The composer may receive SIGHUP without running a finally block.
        if line:
            _save_composer_history(readline)
        return line

    interactive = bool(os.environ.get("TMUX_PANE")) and os.isatty(0)
    path = AIRLOCK_DIR / "draft.json"
    saved = editor.load(path) if interactive else {}
    initial = saved.get("input", "")
    draft = saved.get("preview")

    def persist(text=""):
        if interactive:
            editor.save(path, {"input":text, "preview":draft} if text or draft else {})

    def edit(text, hint="", fullscreen=False):
        history = [readline.get_history_item(i) for i in range(1, readline.get_current_history_length()+1)]
        return editor.edit(text, persist, _set_composer_height,
                           [h for h in history if h and not h.startswith(":")], hint, fullscreen)

    notice = ""
    def feedback(message):
        nonlocal notice
        if interactive:
            notice = clean(re.sub(r"\x1b\[[0-9;]*m", "", message)).replace("\n", " ").strip()
        else:
            print(message)

    review_again = False
    if initial:
        print("已恢复草稿")
    print(ink("Ctrl+K 命令   Ctrl+R 搜索   Ctrl+E 全屏", "90"))
    try:
        while True:
            try:
                force = False
                if interactive:
                    if draft:
                        raw = editor.review(draft, notice)
                        typed = ""
                        if isinstance(raw, tuple):
                            raw, typed = raw
                        notice = ""
                        if raw == ":back":
                            initial = draft["text"]
                            review_again = True
                            draft = None
                            persist(initial)
                            continue
                    else:
                        hint = "已恢复草稿 · ^J 换行  ^O 预览  ^E 全屏" if initial else ""
                        if review_again:
                            hint = "已返回原文 · Enter 重新预览  ^C 清空"
                        raw, force = edit(initial, notice or hint)
                        notice = ""
                        if review_again:
                            force = True
                            review_again = False
                    initial = ""
                    if raw and not raw.startswith(":"):
                        readline.add_history(raw)
                        _save_composer_history(readline)
                    if raw.startswith(":") and not force:
                        persist()
                else:
                    raw = read_line("❯ ")
                pasted = force or "\n" in raw or "\r" in raw
                line = raw.strip()
                if not line:
                    continue
                if draft and line not in (":send",":tr",":edit",":cancel",":q",":quit",":exit") and not line.startswith((":lang ",":p ",":preview ")) and line not in (":m",":multi"):
                    print("待确认 · 未发送，请编辑或取消预览")
                    continue
                if pasted:
                    # Treat pasted commands as a single draft, never as control input.
                    line = ":preview"
                if line == ":theme" or line.startswith(":theme "):
                    toggle_theme(line.partition(" ")[2].strip())
                    continue
                if line.split()[0] in (":sessions", ":new", ":switch", ":rename", ":close", ":restore", ":delete", ":pin"):
                    try:
                        choose_session(line)
                    except ValueError as exc:
                        print(clean(str(exc)))
                    continue
                if line in (":q", ":quit", ":exit"):
                    break
                multiline = line in (":m", ":multi")
                if multiline:
                    draft = None
                    _set_composer_height(8)
                    print("逐行输入 · :undo 撤销一行 · :end 预览 · :cancel 放弃")
                    lines = []
                    while True:
                        part = read_line("… ")
                        if part == ":cancel":
                            lines.clear()
                            persist()
                            _set_composer_height(4)
                            break
                        if part == ":end":
                            break
                        if part == ":undo":
                            if lines:
                                lines.pop()
                            persist("\n".join(lines))
                            print(f"剩余 {len(lines)} 行")
                            continue
                        lines.append(part)
                        persist("\n".join(lines))
                    source = "\n".join(lines)
                    if not source.strip():
                        _set_composer_height(4)
                        continue
                if line == ":cancel":
                    draft = None
                    _set_composer_height(4)
                    persist()
                    feedback("已取消预览")
                    continue
                if line == ":tr" and draft and interactive:
                    previous = draft.get("translated_text", "")
                    if not previous:
                        feedback("没有可编辑的译文")
                        continue

                    try:
                        edited, _ = editor.edit(previous + typed, lambda _: None, _set_composer_height, [],
                                                "修改译文 · Enter 保存  Esc 返回", True)
                    except KeyboardInterrupt:
                        continue
                    if edited.strip() and edited != previous:
                        draft["translated_text"] = edited
                        draft.pop("request_id", None)
                        persist()
                    continue
                if line == ":edit":
                    if not draft:
                        feedback("请先用 :p 或 :m 生成预览")
                        continue
                    previous = draft["text"]
                    draft = None
                    if interactive:
                        source, _ = edit(previous, "修改原文 · Enter 预览", True)
                    else:
                        readline.set_startup_hook(lambda: readline.insert_text(previous))
                        try:
                            source = read_line("编辑 › ")
                        finally:
                            readline.set_startup_hook(None)
                    if not source.strip():
                        _set_composer_height(4)
                        continue
                if multiline or pasted or line == ":edit" or line.startswith((":p ", ":preview ")):
                    draft = None
                    if pasted:
                        source = raw.replace("\r\n", "\n").replace("\r", "\n")
                    elif line.startswith((":p ", ":preview ")):
                        source = line.split(maxsplit=1)[1]
                    persist(source)
                    initial = source
                    print(ink("正在翻译…", "90"), flush=True)
                    result = api("POST", "/api/translate", {"text": source})
                    draft = {
                        "text": source,
                        "translated_text": result["translated_text"],
                        "sandbox_language": result["target_lang"],
                    }
                    initial = ""
                    persist()
                    if interactive:
                        continue
                    _set_composer_height(8)
                    feedback(ink("原文  ", "90") + clean(source))
                    label = "直通" if result.get("passthrough") else "译文"
                    feedback(ink(label + "  ", "36") + clean(draft["translated_text"]))
                    feedback(ink("待确认   :edit 修改   :send 发送   :cancel 放弃", "33"))
                    continue
                if line == ":send":
                    if draft is None:
                        feedback("没有待确认的预览")
                        continue
                    if "translated_text" in draft and not draft["translated_text"].strip():
                        feedback("译文为空，请用 :tr 修改或 :edit 重新预览")
                        continue
                    payload = draft
                elif line == ":re":
                    latest = read_latest_replies(MIRROR_LOG, limit=1)
                    if not latest:
                        feedback(ink("暂无可重译的历史最终回复", "33"))
                        continue
                    rec = latest[-1]
                    print(ink("正在重新翻译最新回复…", "90"), flush=True)
                    re_res = api("POST", "/api/retranslate", {
                        "id": rec.get("id") or "",
                        "message_id": rec.get("message_id") or "",
                    })
                    feedback(ink(f"✓ 已重译为 {re_res.get('target_lang')} ({re_res.get('latency_sec', 0)}s)，按 F8 可查看全文", "32"))
                    continue
                elif line.startswith(":lang "):
                    parts = line.split()
                    body: dict[str, str] = {}
                    if len(parts) >= 2:
                        body["sandbox_language"] = parts[1]
                    if len(parts) >= 3:
                        body["mirror_language"] = parts[2]
                    if not body or len(parts)>3:
                        feedback("用法  :lang <发送和回复语言> [阅读语言]  例如 :lang en-US zh-CN")
                        continue
                    st = api("POST", "/api/config", body)
                    draft = None
                    _set_composer_height(4)
                    persist()
                    feedback(ink(f"✓ 发送和回复 {st['sandbox_language']} · 阅读 {st['mirror_language']}", "32"))
                    continue
                elif line.startswith(":split "):
                    percent = int(line.split()[1])
                    if not 30 <= percent <= 70:
                        feedback("原文宽度应在 30 到 70 之间")
                        continue
                    change_layout("split",percent)
                    continue
                elif line.startswith(":layout "):
                    change_layout(line.partition(" ")[2].strip())
                    continue
                elif line in (":copy", ":copy-en"):
                    feedback(copy_reply(line == ":copy-en"))
                    continue
                elif line == ":status":
                    st = api("GET", "/api/status")
                    paused = "⚠ 熔断暂停" if st.get("sandbox_paused") else "运行正常"
                    q = st.get("queue_depth", 0)
                    feedback(ink(
                        f"状态: {paused} | 模型: {st.get('translator_model')} | "
                        f"语言: {st.get('sandbox_language')}⇄{st.get('mirror_language')} | "
                        f"已跳过工具: {st.get('tool_steps_skipped_total', 0)} | 翻译队列: {q}",
                        "36",
                    ))
                    continue
                elif line == ":full":
                    if os.environ.get("TMUX"):
                        subprocess.run(
                            ["tmux", "display-popup", "-E", "-w", "86%", "-h", "84%",
                             sys.executable, str(Path(__file__).resolve()), "reader"],
                            check=False,
                        )
                    else:
                        show_reader_popup()
                    continue
                elif line.startswith(":"):
                    feedback("F1 帮助   :p 预览   :edit 修改   :send 确认   :cancel 取消   :m 多行   :q 离开")
                    continue
                else:
                    payload = {"text": line}
                draft = payload
                payload.setdefault("request_id", secrets.token_hex(16))
                persist()
                _set_composer_height(4)
                print(ink("正在投递…", "90"), flush=True)
                result = api("POST", "/api/send", dict(payload, mode="tmux"))
                draft = None
                persist()
                feedback(ink("已确认此前投递，未重复发送" if result and result.get("duplicate") else "✓ 已投递到 Claude", "32"))
            except KeyboardInterrupt:
                review_again = False
                if not draft or not draft.get("request_id"):
                    draft = None
                    persist()
                initial = ""
                _set_composer_height(4)
                feedback("\n已取消输入。已投递的请求请在原生窗口查看。")
            except urllib.error.HTTPError as exc:
                try:
                    message = json.loads(exc.read()).get("error") or f"HTTP {exc.code}"
                except (ValueError, AttributeError):
                    message = f"HTTP {exc.code}"
                notice = clean(message).replace("\n"," ")+" · ^E 修改  Esc 返回"
                print(ink(clean(message), "31"))
            except (OSError, ValueError, KeyError):
                notice = "未确认投递，请先核对原生终端 · Esc 返回"
                print(ink("无法确认发送状态，请先查看原生窗口。未自动重试。", "31"))
    except EOFError:
        pass
    subprocess.run(["tmux", "detach-client", "-s", "studio"], check=False)


def choose_layout(mode, width, height):
    if mode != "auto":
        return mode
    if width >= 118:
        return "split"
    return "stack" if height >= 32 else "original"


LAYOUTS = {"auto":"自动", "split":"左右双栏", "stack":"上下双栏",
           "original":"仅原文", "mirror":"仅译文"}


def apply_layout(tm, force=False):
    """Reparent only the private viewer panes. Native PTY and composer stay alive."""
    def run(*args):
        return subprocess.check_output([*tm,*args], text=True, stderr=subprocess.PIPE).strip()
    prefs = editor.load(AIRLOCK_DIR/"layout.json")
    opt = lambda k:run("show-options","-qv","-t","studio","@"+k)
    left,feed,entry = (opt(k) for k in ("left","feed","entry"))
    if not all(re.fullmatch(r"%\d+", p) for p in (left,feed,entry)):
        return
    w,h = map(int,run("display-message","-p","-t",entry,"#{window_width} #{window_height}").split())
    mode = choose_layout(prefs.get("mode","auto"), w,h)
    if mode == opt("mode") and not force:
        return
    def parked(pane):
        return run("display-message","-p","-t",pane,"#{window_index}") != "0"
    if parked(left):
        run("join-pane","-d","-h","-b","-s",left,"-t",feed)
    if not parked(feed):
        run("break-pane","-d","-s",feed,"-t","studio:2")
    if mode!="original":
        run("join-pane","-d","-v" if mode=="stack" else "-h","-s",feed,"-t",left)
    if mode=="mirror":
        run("break-pane","-d","-s",left,"-t","studio:2")
    if mode=="split":
        width = int(prefs.get("width",50))
        run("resize-pane","-t",left,"-x",str(max(20,w*width//100)))
    run("set-option","-t","studio","@mode",mode)
    run("select-pane","-t",entry)
    run("set-option","-p","-t",entry,"@label","输入 · "+LAYOUTS[mode]+" · ^K 命令")


def change_layout(mode,width=None):
    if mode not in LAYOUTS:
        print("可选布局 · auto split stack original mirror")
        return
    path = AIRLOCK_DIR/"layout.json"
    prefs = editor.load(path)
    prefs["mode"]=mode
    if width:
        prefs["width"]=width
    editor.save(path,prefs)
    apply_layout(["tmux"], True)


def palette():
    """Searchable actions do not inject command strings into a draft."""
    from fclaude import _airlock_api_request as api
    from terminal_mirror import clip_cells
    actions = [("全屏编辑  Ctrl+E","expand"),("翻译预览  Ctrl+O","preview"),
               ("管理截图  Ctrl+P","images"),("会话管理  Ctrl+T","sessions"),
               ("查看回复全文  F8","reader"),("切换主题","theme"),("更改发送、回复和阅读语言","language"),
               ("复制原文","original-copy"),("复制译文","translation-copy"),("查看连接状态","status"),
               ("Mac 系统通知 · "+("关闭" if editor.load(AIRLOCK_DIR/"notify.json").get("enabled") else "开启"),"notify"),
               ("测试系统通知 · Prism","notify-test"),("快捷键帮助","help")]
    actions += [("布局 · "+label,mode) for mode,label in LAYOUTS.items()]
    pos, query = 0,""
    with editor.raw():
        while True:
            matched = [(label, op) for label,op in actions if query.casefold() in (label+" "+op).casefold()]
            w,h = shutil.get_terminal_size()
            pos = max(0,min(pos,len(matched)-1))
            body = ["  棱镜命令 · 输入关键字    "+query, ""]
            start = max(0,pos-h+6)
            for n,(label,_) in enumerate(matched[start:start+max(h-5,1)],start):
                body.append(("\033[7m" if n==pos else "")+clip_cells("  "+label,w-1)+"\033[0m")
            print("\033[H\033[2J"+"\r\n".join(body)+f"\033[{h};1H ↑↓ 选择   Enter 执行   Esc 返回",end="",flush=True)
            k=editor.key()
            if k in ("\x03","\033"):
                return
            if k=="\r" and matched:
                op=matched[pos][1]
                break
            if k in ("\033[A","\033[B"):
                pos+=1 if k.endswith("B") else -1
            elif k=="\x7f":
                query=query[:-1]
                pos=0
            elif isinstance(k,str) and k.isprintable():
                query+=k
                pos=0
    print("\033[H\033[2J",end="")
    if op in LAYOUTS:
        change_layout(op)
    elif op in ("expand","preview","images"):
        pane = subprocess.check_output(["tmux","show-options","-qv","-t","studio","@entry"],text=True).strip()
        subprocess.run(["tmux","send-keys","-t",pane,{"expand":"C-e","preview":"C-o","images":"C-p"}[op]])
    elif op=="help":
        editor.help_view(HELP)
    elif op=="reader":
        show_reader_popup()
    elif op=="theme":
        toggle_theme()
    elif op=="sessions":
        choose_session()
    elif op=="language":
        codes=input("发送和回复语言、阅读语言（例如 en-US zh-CN） › ").split()
        if len(codes)==2 and all(re.fullmatch(r"[a-z]{2}(?:-[A-Z]{2})?",c) for c in codes):
            api("POST","/api/config",dict(zip(("sandbox_language","mirror_language"),codes)))
        elif codes:
            input("语言格式有误 · 按回车返回")
    elif op=="notify-test":
        print("正在测试 Prism 通知，首次使用请允许系统通知。", flush=True)
        input(editor.notification_test()+" · 回车返回")
    elif op=="notify":
        path=AIRLOCK_DIR/"notify.json"
        enabled=not editor.load(path).get("enabled")
        editor.save(path,{"enabled":enabled})
        input(("已开启" if enabled else "已关闭")+"当前会话的 Mac 通知 · 回车返回")
    elif op=="status":
        state=api("GET","/api/status")
        input(f"队列 {state['queue_depth']} · {clean(state['sandbox_language'])} ⇄ {clean(state['mirror_language'])} · 回车返回")
    else:
        input(copy_reply(op=="original-copy")+" · 回车返回")


def reflow(socket_name: str | None, entry: str) -> None:
    time.sleep(0.03)
    tm = ["tmux", "-L", socket_name] if socket_name else ["tmux"]
    saved = subprocess.run(tm + ["show-options", "-pqv", "-t", entry, "@input_rows"],
                           text=True, capture_output=True)
    rows = saved.stdout.strip() if saved.stdout.strip() in {str(i) for i in range(4,8)} else "4"
    if subprocess.check_output(tm+["display-message","-p","-t",entry,"#{window_zoomed_flag}"]).strip()!=b"1":
        subprocess.run(tm + ["resize-pane", "-t", entry, "-y", rows], capture_output=True)
        apply_layout(tm)


HELP = """
  ◢  Prism Terminal · 棱镜终端    快捷键与命令

  ^K 命令   ^E 全屏   ^P 附件   ^V 截图   ^J 换行   ^O 预览\n  ^Z 撤销   ^Y 重做   :layout auto / split / stack / original / mirror
  Ctrl+T / Alt+1…9   管理会话 / 切换会话（保留远端进程）
  :sessions          :new 名称   :switch 编号   :rename 名称
  :close [编号]      :restore [编号]   :delete [编号] 二次确认
  滚轮 / PgUp PgDn   原文与镜像同步滚动
  Ctrl+Home / F5     最早记录 / 返回实时
  F6 / F7            双语记录 / 搜索记录（n/N/Esc）
  F8                 全文（← → 选篇，/ 搜索，c 复制，q 关闭）
  F9 / F10           复制当前译文 / 原文   Alt+← → 栏宽  :split 55
  F11 / :theme       切换浅色或深色   :theme light / :theme dark
  F12                切换系统文本选择与同步滚动
  Ctrl+G / F2        切换原生终端与输入框
  F3 / F4            放大当前窗格 / 离开棱镜终端（保留会话）

  预览中  ^E 改原文  ^O 改译文  直接打字追加到译文，Enter 仅保存编辑
  :p 文本  预览  :edit 改原文  :tr 改译文  :send 确认  :cancel 放弃
  :m                 多行输入   :undo 撤销一行   :end 预览
  :re                重译最新回复   :lang en-US zh-TW 换语种
  :copy / :copy-en   无串栏一键复制最新译文 / 原文
  :status / :full    查看运行态势 / 弹出全文阅读器
  ↑ ↓ / Ctrl+R       浏览 / 搜索输入历史，Ctrl+C 清空草稿

  按回车关闭帮助
"""


def configure_keys(run, left: str, feed: str, entry: str, history: str) -> None:
    run(
        "set-option", "-g", "window-status-current-format",
        "#{?#{e|<:#{client_width},76}, F1 帮助 ,#{?#{e|<:#{client_width},104}, ^K 命令  F4 离开 , ^K 命令  ^T 会话  F2 切换  F4 离开 }}",
    )
    run(
        "bind-key", "-n", "F1", "display-popup", "-E", "-w", "94%", "-h", "90%",
        sys.executable, str(Path(__file__).resolve()), "help",
    )
    run(
        "bind-key", "-n", "F8", "display-popup", "-E", "-w", "86%", "-h", "84%",
        sys.executable, str(Path(__file__).resolve()), "reader",
    )
    script = [sys.executable, str(Path(__file__).resolve())]
    run("bind-key", "-n", "F11", "run-shell", "-b", shlex.join([*script, "theme"]))
    run("bind-key", "-n", "C-t", "display-popup", "-E", "-w", "94%", "-h", "80%", *script, "sessions")
    palette = shlex.join([*script,"palette"])
    run("bind-key","-n","C-k","if-shell","-F","#{==:#{pane_id},"+entry+"}",
        "display-popup -E -w 88% -h 80% "+palette,"send-keys C-k")
    run("bind-key", "-n", "C-v", "if-shell", "-F", "#{==:#{pane_id}," + entry + "}",
        "send-keys -t " + entry + " C-v",
        "select-window -t studio:0 ; select-pane -t " + entry + " ; send-keys -t " + entry + " C-v")
    for i in range(1, 10):
        run("bind-key", "-n", f"M-{i}", "run-shell", "-b", shlex.join([*script, "switch", str(i)]))
    for key, kind in (("F9", "translation"), ("F10", "original")):
        cmd = shlex.join([sys.executable, str(Path(__file__).resolve()), "copy", kind])
        run("bind-key", "-n", key, "run-shell", "-b", cmd)
    run(
        "bind-key", "-n", "F12", "if-shell", "-F", "#{mouse}",
        'set-option -g mouse off ; display-message "系统选择 · F12 恢复同步滚动"',
        'set-option -g mouse on ; display-message "已恢复同步滚动"',
    )
    # The alternate screens in the main window have no outer scrollback.
    # Relay wheel events from either half to the same native tmux history.
    for event, code in (("WheelUpPane", "10"), ("WheelDownPane", "0e")):
        run(
            "bind-key", "-n", event, "if-shell", "-F",
            "#{&&:#{==:#{window_index},0},#{!=:#{mouse_pane}," + entry + "}}",
            f"send-keys -t {feed} -H {code}",
            'if -Ft= "#{pane_in_mode}" "send -M" "copy-mode -et= -u"'
            if event == "WheelUpPane"
            else "send -M",
        )
    for key, code, fallback in (
        ("PPage", "15", "copy-mode -e -u"),
        ("NPage", "04", "send-keys -X page-down"),
        ("C-Home", "14", "copy-mode ; send-keys -X history-top"),
        ("C-End", "0c", "send-keys -X cancel"),
    ):
        run(
            "bind-key", "-n", key, "if-shell", "-F", "#{==:#{window_index},0}",
            "if -F '#{&&:#{window_zoomed_flag},#{==:#{pane_id}," + entry + "}}' 'send-keys " +
            key + "' 'send-keys -t " + feed + " -H " + code + "'", fallback,
        )
    run(
        "bind-key", "-n", "F5", "select-window", "-t", "studio:0", r"\;",
        "send-keys", "-t", feed, "-H", "0c",
    )
    run(
        "bind-key", "-n", "F7", "select-window", "-t", "studio:1", r"\;",
        "copy-mode", "-t", history, r"\;", "command-prompt", "-p", "搜索双语记录",
        'send-keys -X search-backward "%%%"',
    )
    run(
        "bind-key", "-n", "F6", "if-shell", "-F", "#{==:#{window_index},0}",
        "select-window -t studio:1", "select-window -t studio:0",
    )
    for key in ("C-g", "F2"):
        run(
            "bind-key", "-n", key, "if-shell", "-F", "#{==:#{pane_id}," + entry + "}",
            "select-window -t " + left + " ; select-pane -t " + left, "select-window -t studio:0 ; select-pane -t " + entry,
        )
    for key, action in (("M-Left", "-L"), ("M-Right", "-R")):
        run("bind-key", "-n", key, "resize-pane", "-t", left, action, "4")
    run("bind-key", "-n", "F3", "resize-pane", "-Z")
    run("bind-key", "-n", "F4", "detach-client")


def configure_view(run, left: str, feed: str, entry: str, socket_name: str) -> None:
    for pane, label in [
        (left, "Claude Code · 原文"),
        (feed, "双语镜像 · 工具原文"),
        (entry, "输入 · Ctrl+R 搜索"),
    ]:
        run("set-option", "-p", "-t", pane, "@label", label)
    run("set-option", "-g", "window-status-format", "")
    run("set-option", "-g", "status-justify", "left")
    run("set-option", "-g", "base-index", "0")
    run("set-option", "-w", "automatic-rename", "off")
    run("rename-window", "-t", left, "terminal")
    history = run(
        "new-window", "-d", "-t", "studio:1", "-n", "history", "-P", "-F", "#{pane_id}",
        sys.executable, str(HERE / "fclaude.py"), "mirror", "--both", "-f", "-n", "200",
    )
    run("set-option", "-p", "-t", history, "@label", "双语对话记录 · F6 返回 · F7 搜索")
    for role, pane in (("left",left),("feed",feed),("entry",entry)):
        run("set-option","-t","studio","@"+role,pane)
    run("set-option","-g","status-left-length","16")
    run("set-option","-g","@left",left)
    configure_keys(run, left, feed, entry, history)
    resize = shlex.join([sys.executable, str(Path(__file__).resolve()), "reflow", socket_name, entry])
    run("set-hook", "-g", "client-resized", "run-shell -b " + shlex.quote(resize))


def launch() -> None:
    # The Mac launcher supplies one opaque viewer ID across SSH retries only.
    reconnecting = False
    viewer = os.environ.get("PRISM_VIEWER", "")
    saved = None
    if re.fullmatch(r"[0-9a-f]{24}", viewer):
        saved = HERE.parent / ".runtime/airlock/viewers" / viewer
        if saved.is_file():
            key = saved.read_text().strip()
            if KEY.fullmatch(key) or key == "main":
                os.environ["PRISM_SESSION"] = key
                reconnecting = key != "main"
        for path in saved.parent.glob("*"):
            if re.fullmatch(r"[0-9a-f]{24}", path.name) and path.stat().st_mtime < time.time()-86400:
                path.unlink(missing_ok=True)
    while True:
        key = _launch_once(reconnecting)
        reconnecting = False
        if not key or (key != "main" and not KEY.fullmatch(key)):
            break
        os.environ["PRISM_SESSION"] = key
        if saved:
            _save_private_file(saved, key)


def _launch_once(reconnecting=False):
    from fclaude import _airlock_api_request as api, _start_airlock

    # OpenSSH leaves the remote Unix socket behind after disconnect.
    clip = _mac_socket()
    if clip:
        atexit.register(clip.unlink, missing_ok=True)

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("请使用交互终端，SSH 连接需加 -tt。")
    if not shutil.which("tmux"):
        sys.exit("请在服务器安装 tmux。")
    cols, rows = shutil.get_terminal_size()
    if cols < 68 or rows < 22:
        sys.exit("请将终端放大到至少 68 列、22 行。")

    # Self-healing connect: auto-start host Airlock if stopped
    try:
        status = api("GET", "/api/status")
    except urllib.error.HTTPError:
        sys.exit("会话或授权无效，请重新打开棱镜终端。")
    except (OSError, ValueError, KeyError):
        print(ink("宿主机上的棱镜服务尚未启动，正在自动拉起…", "33"), flush=True)
        try:
            _start_airlock()
            status = api("GET", "/api/status")
        except Exception:
            sys.exit("无法连接或自动启动宿主机上的棱镜服务。请检查 python3 scripts/fclaude.py airlock status")

    try:
        if status.get("profile") == "prism-standard":
            from prism_network import MESSAGES
            print("正在预检终端网络…", flush=True)
            state = api("POST", "/api/network", {})["network"]
            if state != "passed":
                sys.exit(MESSAGES[state] + "。按住 Shift 点击棱镜，在服务器管理中按 N 配置代理。")
            print(MESSAGES[state], flush=True)
        elif status.get("sandbox_runtime") == "runsc-stealth":
            from prism_health import gateway_ready
            print("正在预检独立网关…", flush=True)
            if not gateway_ready():
                sys.exit("内部网络或网关 HTTPS 预检失败，已停止连接。")
        if not status["sandbox_running"]:
            sys.exit("沙箱未运行。请先执行 python3 scripts/fclaude.py up --profile profiles/tw-res-dev.yaml")
        if status["sandbox_paused"]:
            sys.exit("沙箱已被 seccheck 行为熔断器暂停。核对日志后可执行 python3 scripts/fclaude.py resume 解冻。")
        if not status["translator_configured"] and status.get("profile") != "prism-standard":
            sys.exit("棱镜尚未配置翻译服务（请检查宿主机 .secrets.env）。")
        session = status["tmux_session"]
        # An SSH retry must not resurrect a session the user explicitly closed.
        if reconnecting:
            if not status["tmux_attached"]:
                sys.exit("会话已关闭。请重新打开棱镜，按 Ctrl+T 选择恢复。")
        else:
            api("POST", "/api/tmux-ensure", {"launch_claude": True})
    except (OSError, ValueError, KeyError):
        sys.exit("棱镜终端初始化失败。请检查 python3 scripts/fclaude.py airlock status")

    # One independent outer server per viewer. No changes to existing host
    # key bindings, and disconnecting never kills the inner sandbox session.
    tm = ["tmux", "-L", "studio-" + secrets.token_hex(6), "-f", "/dev/null"]
    env = os.environ.copy()
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)

    def run(*args: str) -> str:
        return subprocess.check_output(tm + list(args), env=env, text=True).strip()

    def on_disconnect(signum, frame):
        raise SystemExit(0)

    previous = signal.signal(signal.SIGHUP, on_disconnect)
    native = [sys.executable, str(Path(__file__).resolve()), "native", session]
    names = api("GET", "/api/sessions")["items"]
    api("POST", "/api/sessions", {"op":"read"})
    title = next(item["name"] for item in names if item["id"] == session_key())
    try:
        left = run(
            "new-session", "-d", "-s", "studio", "-x", str(cols), "-y", str(rows),
            "-P", "-F", "#{pane_id}", *native,
        )
        for option, value in [
            ("mouse", "on"), ("prefix", "C-a"), ("history-limit", "12000"),
            ("escape-time", "10"), ("focus-events", "on"), ("allow-passthrough", "on"),
            ("status-right-length", "48"),
            ("status-right", "#[fg=colour114] 就绪  "),
            ("status-left-length", "14"),
            ("pane-border-status", "top"), ("pane-border-format", "  #{@label}  "),
        ]:
            # Gracefully ignore options unsupported on older tmux builds (e.g. allow-passthrough < 3.3)
            subprocess.run(tm + ["set-option", "-g", option, value], env=env, capture_output=True)
        apply_theme(run, read_theme())
        # Full-width composer keeps the two terminal viewports aligned.
        feed = run(
            "split-window", "-d", "-h", "-p", "50", "-t", left, "-P", "-F", "#{pane_id}",
            sys.executable, str(HERE / "terminal_mirror.py"), left, session,
        )
        width = editor.load(AIRLOCK_DIR/"layout.json").get("width", 50)
        if isinstance(width,int) and 30 <= width <= 70 and width != 50:
            run("resize-pane","-t",left,"-x",f"{width}%")
        entry = run(
            "split-window", "-v", "-f", "-l", "4", "-t", feed, "-P", "-F", "#{pane_id}",
            sys.executable, str(Path(__file__).resolve()), "compose",
        )
        configure_view(run, left, feed, entry, tm[2])
        translated = status["translator_configured"]
        label = "原文 · " if translated else "原生直输 · 翻译未配置 · "
        run("set-option", "-p", "-t", left, "@label", label + title)
        run("select-pane", "-t", entry)
        apply_layout(tm)
        if not translated and run("show-options", "-qv", "-t", "studio", "@mode") != "mirror":
            run("select-pane", "-t", left)
        subprocess.run(tm + ["attach-session", "-t", "studio"], env=env, check=True)
        return run("show-options", "-qv", "-t", "studio", "@next_session")
    finally:
        signal.signal(signal.SIGHUP, previous)
        subprocess.run(tm + ["kill-server"], env=env, stderr=subprocess.DEVNULL)


if __name__ == "__main__":
    if sys.argv[1:] == ["theme"]:
        toggle_theme()
    elif sys.argv[1:2] == ["native"]:
        native_view()
    elif sys.argv[1:2] in (["sessions"], ["switch"]):
        try:
            choose_session("" if len(sys.argv) == 2 else ":switch " + sys.argv[2])
        except (OSError, ValueError, EOFError) as exc:
            message = "操作失败，请检查会话状态或连接"
            if isinstance(exc, ValueError):
                message = clean(str(exc))
            elif isinstance(exc, urllib.error.HTTPError):
                try:
                    message = clean(json.load(exc)["error"])
                except (OSError, ValueError, KeyError):
                    pass
            subprocess.run(["tmux", "display-message", message.replace("#", "##")])
    elif sys.argv[1:2] == ["reflow"]:
        reflow(sys.argv[2], sys.argv[3])
    elif sys.argv[1:] == ["help"]:
        editor.help_view(HELP)
    elif sys.argv[1:] == ["palette"]:
        palette()
    elif sys.argv[1:] == ["reader"]:
        show_reader_popup()
    elif sys.argv[1:2] == ["copy"]:
        try:
            message = copy_reply(sys.argv[2:] == ["original"])
        except OSError:
            message = "无法复制，请检查本地文件权限"
        subprocess.run(["tmux", "display-message", message], check=False)
    elif sys.argv[1:] == ["compose"]:
        compose()
