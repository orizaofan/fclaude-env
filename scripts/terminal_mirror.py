"""Read-only zero-flicker view of a neighbouring tmux pane. No network access or key injection."""
from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import termios
import time
import tty
import unicodedata

from studio_terminal import AIRLOCK_DIR, apply_theme, clean, read_theme, readable_translation, theme_color

LOG = AIRLOCK_DIR / "mirror.jsonl"
STATE_FILE = AIRLOCK_DIR / "state.json"
TURN = re.compile(r"^( *)([❯●⏺])\s+(.*)")
# A tool header, a child branch, and its continuation lines are never UI strings.
TOOL = re.compile(r"^(?:[\w.:/-]+\s*\(|(?:Called|Ran|Read|Searched|Wrote|Edited|Updated)\s)")
BORDER = re.compile(r"^[─━╌┄═]{3,}")
STATUS = {
    "auto mode on": "自动模式已开启",
    "accept edits on": "自动接受编辑",
    "plan mode on": "计划模式已开启",
    "bypass permissions on": "跳过权限确认",
    "shift+tab to cycle": "Shift+Tab 切换",
    "esc to interrupt": "Esc 中断",
    "esc to cancel": "Esc 取消",
    "enter to confirm": "回车确认",
    "ctrl+o to expand": "Ctrl+O 展开",
    "ctrl+o to collapse": "Ctrl+O 折叠",
    "? for shortcuts": "? 查看快捷键",
}
MODE = re.compile("|".join(map(re.escape, STATUS)), re.I)

# DEC Mode 2026: Synchronized Output (atomic frame swap; ignored harmlessly if unsupported)
SYNC_BEGIN = "\033[?2026h"
SYNC_END = "\033[?2026l"


def cells(s: str) -> int:
    if s.isascii():
        return len(s)
    return sum(
        0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in "FW" else 1
        for ch in s
    )


def clip_cells(s: str, width: int) -> str:
    """Clip a single line to at most `width` terminal cells without breaking wide glyphs."""
    if width <= 0 or not s:
        return ""
    if s.isascii():
        return s[:width]
    if cells(s) <= width:
        return s
    out: list[str] = []
    used = 0
    for ch in s:
        w = 0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in "FW" else 1
        if used + w > width:
            break
        out.append(ch)
        used += w
    return "".join(out)


def fit(text: str, width: int, rows: int | None) -> list[str]:
    """Only translated blocks may rewrap, never displace the rows below them."""
    lines = [""]
    n = 0
    for ch in text:
        size = 1 if ord(ch) < 128 else (
            0 if unicodedata.combining(ch) else 2 if unicodedata.east_asian_width(ch) in "FW" else 1
        )
        if ch == "\n" or n + size > width:
            if len(lines) == rows:
                while lines[-1] and cells(lines[-1]) + 1 > width:
                    lines[-1] = lines[-1][:-1]
                lines[-1] += "…"
                break
            lines.append("")
            n = 0
            if ch == "\n":
                continue
        lines[-1] += ch
        n += size
    return lines if rows is None else lines + [""] * (rows - len(lines))


def key(text: str) -> str:
    # Claude wraps text to fit its own pane and may render Markdown inline.
    return re.sub(r"[\s`*]", "", text)


def plain_headings(text: str) -> str:
    """Claude renders ATX headings without the Markdown prefix."""
    return re.sub(r"(?m)^[ \t]{0,3}#{1,6}[ \t]+", "", text)


def fit_turn(source_rows: list[str], target: str, width: int) -> list[str]:
    """Align translated paragraphs to their source rows when space allows."""
    spans = []
    for i, line in enumerate(source_rows):
        if not line.strip():
            continue
        if not spans or spans[-1][1] < i:
            spans.append([i, i + 1])
        else:
            spans[-1][1] = i + 1
    paragraphs = re.split(r"\n[ \t]*\n(?:[ \t]*\n)*", target)
    if len(paragraphs) == len(spans):
        block = [""] * len(source_rows)
        for i, ((start, _), paragraph) in enumerate(zip(spans, paragraphs)):
            limit = spans[i+1][0] if i+1 < len(spans) else len(source_rows)
            rows = fit(paragraph, width, limit - start)
            if "".join(rows) != paragraph.replace("\n", ""):
                # Borrow spare rows from the other paragraphs before truncating.
                break
            block[start:limit] = rows
        else:
            return block
    block = fit(target, width, len(source_rows))
    if "".join(block) != target.replace("\n", ""):
        # Prefer the full text with tighter paragraph spacing over truncation.
        compact = re.sub(r"\n[ \t]*\n+", "\n", target)
        block = fit(compact, width, len(source_rows))
    return block


# Use the same visible labels as the Web mirror. Don't discard arbitrary
# punctuation, inline code contents or the destinations in stored records.
_CODE_OR_LINK = (
    r"`([^`\n]+)`"
    r'|\[([^\]\n]+)\]\(https?://(?:[^()\s\\]|\\.|\([^()\s]*\))+(?:[ \t]+"[^"\n]*")?\)'
)
_INLINE = re.compile(
    _CODE_OR_LINK
    + r"|(?<![a-zA-Z0-9_*\\])\*\*(?!\s)([^*\n]+)\*\*(?![a-zA-Z0-9_*])"
    r"|(?<![a-zA-Z0-9_*\\])\*(?!\s)([^*\n]*?[^*\s])\*(?![a-zA-Z0-9_*])"
)
_PARAGRAPH = re.compile(r"\n[ \t]*\n(?:[ \t]*\n)*")


def visible_text(text: str) -> str:
    if "```" in text or "~~~" in text:
        return text
    text = re.sub(r"(?m)^([ \t]{0,3}#{1,6}[ \t]+[^\n]+)\n(?=\S)", r"\1\n\n", text)
    def inline(match):
        value = match[match.lastindex]
        if match.lastindex > 2 and "](" in value:
            return re.sub(_CODE_OR_LINK, lambda m: m[m.lastindex], value)
        return value
    return _INLINE.sub(inline, plain_headings(text))


def pairs(records: list[dict]) -> dict[tuple[str, str], str]:
    result = {}
    replies = {}
    aliases = {}

    def add_unique(role, normalized, target):
        k = (role, normalized)
        if k[1]:
            aliases[k] = target if aliases.get(k, target) == target else None

    for record in records:
        if record.get("kind") == "user_inbound":
            if record.get("passthrough") or (record.get("dispatch") or {}).get("mode") != "tmux":
                continue
            source, target = record.get("translated_text"), record.get("original_text")
            if source and target:
                source = record["dispatch"].get("reply_prefix", "") + source
                result[("user", key(source))] = clean(target).strip()
        elif record.get("kind") == "model_final" and record.get("status") == "ok":
            source, target = record.get("original_text"), readable_translation(record)
            if source and target:
                replies[key(plain_headings(source))] = (source, clean(target).strip())

    for raw_key, (source, target) in replies.items():
        label, translation = visible_text(source), visible_text(target)
        result[("assistant", raw_key)] = translation
        add_unique("assistant", key(label), translation)
        if "```" in source or "~~~" in source:
            continue
        src, dst = _PARAGRAPH.split(label.strip()), _PARAGRAPH.split(translation)
        if len(src) == len(dst) and len(src) > 1:
            labels = [key(text) for text in src]
            for i, (original, translated) in enumerate(zip(labels, dst)):
                if i and len(original) >= 24:
                    add_unique("previous", original, labels[i - 1])
                    if i > 1:
                        add_unique("previous", labels[i - 1] + "\n" + original, labels[i - 2])
                    # A long paragraph can be followed by another short heading.
                    if i > 2 and (labels[i - 2] == "---" or
                                  (len(labels[i - 2]) >= 32 and 4 <= len(labels[i - 1]) < 24)):
                        add_unique("previous", "\n".join(labels[i - 2:i + 1]), labels[i - 3])
                    if i > 3 and labels[i - 3] == "---":
                        add_unique("previous", "\n".join(labels[i - 3:i + 1]), labels[i - 4])
                if len(original) >= 4:
                    add_unique("paragraph", original, translated)
    for k, value in aliases.items():
        if value is None:
            result.pop(k, None)
        else:
            result[k] = value
    return result


class Recent:
    """Incrementally read completed records. Handle partial writes and rotation."""

    def __init__(self, path: Path):
        self.path = path
        self.records: deque[dict] = deque(maxlen=80)
        self.offset = 0
        self.inode = 0
        self.version = 0
        self.translations: dict[tuple[str, str], str] = {}

    def read(self) -> dict[tuple[str, str], str]:
        try:
            stat = self.path.stat()
            if self.inode == stat.st_ino and self.offset == stat.st_size:
                return self.translations
            if self.inode != stat.st_ino or stat.st_size < self.offset:
                self.inode, self.offset = stat.st_ino, max(0, stat.st_size - 1024 * 1024)
                self.records.clear()
                self.version += 1
            with self.path.open("rb") as stream:
                stream.seek(self.offset)
                data = stream.read()
        except OSError:
            return self.translations
        end = data.rfind(b"\n") + 1
        if end <= 0:
            if not self.records and self.translations:
                self.translations = {}
                self.version += 1
            return self.translations
        self.offset += end
        for line in data[:end].splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                self.records.append(record)
        self.translations = pairs(list(self.records))
        self.version += 1
        return self.translations


def preceding_paragraph(lines, start, end, fragment, translations):
    """Require two exact following blocks for a short suffix or a divider."""
    if len(fragment) < 4:
        return None
    following = []
    i = end + 1
    for count in (1, 2, 3, 4):
        if count >= 3 and following[0] != "---":
            if count == 4 or len(following[0]) < 32 or not 4 <= len(following[1]) < 24:
                break
        if i + 1 >= len(lines) or lines[i].strip() or not lines[i + 1].strip():
            return None
        i += 1
        first = i
        while i < len(lines) and lines[i].strip():
            row = lines[i]
            if not row.startswith("  ") or row.lstrip().startswith(("⎿", "❯", "●", "⏺", "⏵", "⚠")):
                return None
            i += 1
        following.append(key("".join(lines[first:i])))
        anchor = "\n".join(following)
        if len(fragment) < 8 and (count < 2 or len(anchor) < 64):
            continue
        if len(fragment) + len(anchor) < 48 or not translations.get(("paragraph", following[-1])):
            continue
        prior = translations.get(("previous", anchor))
        if prior and (prior == fragment or (start == 0 and prior.endswith(fragment))):
            return translations.get(("paragraph", prior)), prior != fragment
    return None


def render(lines: list[str], translations: dict, width: int) -> list[tuple[str, str]]:
    """Return one row per source row. Unknown or ambiguous content stays verbatim."""
    out = [(clean(line), "") for line in lines]
    tool_output = False
    i = 0
    while i < len(lines):
        raw = lines[i]
        text = raw.strip()
        mark = TURN.match(raw)
        # Tool output can itself contain status strings and bullet markers.
        if text.startswith("⎿") or (mark and mark[2] != "❯" and TOOL.match(mark[3])):
            tool_output = True
            i += 1
            continue
        if tool_output and (not text or raw.startswith("  ")):
            i += 1
            continue
        tool_output = False
        detached = raw.startswith("  ") and text and (i == 0 or not lines[i - 1].strip())
        if mark or detached:
            role = "user" if mark and mark[2] == "❯" else "assistant"
            prefix = mark[1] + mark[2] + " " if mark else "  "
            parts = []
            gap = False
            match = None
            cropped = False
            for j in range(i, len(lines)):
                # Blank rows belong to the reply. Only nonblank continuation
                # rows count toward the match, so trailing gaps stay untouched.
                if j > i and not lines[j].strip():
                    if not mark:
                        break
                    gap = True
                    continue
                if j > i and (
                    not lines[j].startswith("  ")
                    or lines[j].lstrip().startswith(("⎿", "❯", "●", "⏺", "⏵", "⚠"))
                    or BORDER.match(lines[j].strip())
                ):
                    break
                part = mark[3] if mark and j == i else lines[j]
                parts.append(key(plain_headings(part) if role == "assistant" else part))
                joined = "".join(parts)
                target = translations.get((role, joined)) if mark else None
                if (not target and role == "assistant" and not gap
                        and (j + 1 == len(lines) or not lines[j + 1].strip())):
                    if len(joined) >= 32:
                        target = translations.get(("paragraph", joined))
                    if not target and detached and not mark:
                        context = preceding_paragraph(lines, i, j, joined, translations)
                        if context:
                            target, cropped = context
                if target:
                    match = (j, target)
            if match:
                last, target = match
                available = max(2, width - cells(prefix))
                block = fit_turn(lines[i : last + 1], target, available)
                if cropped and "".join(block) != target.replace("\n", ""):
                    # Keep the visible tail of the translation at the top of the viewport.
                    block = fit(target, available, None)[-len(block):]
                elif role == "assistant" and "".join(block) != target.replace("\n", ""):
                    # Expand into the empty gap only. Never move the following
                    # prompt, tool output, or native status line.
                    while last + 1 < len(lines) and not lines[last + 1].strip():
                        last += 1
                    block = fit_turn(lines[i : last + 1], target, available)
                    if "".join(block) != target.replace("\n", "") and available >= 8:
                        block[-1] = clip_cells(block[-1], available - 4) + "… F8"
                for n, row in enumerate(block):
                    label = prefix if n == 0 else " " * cells(prefix)
                    out[i + n] = (label + row if row else "", "36" if role == "user" else "32")
                i = last + 1
                continue
        if text.startswith(("⏵", "⏸", "⏢", "⏩")) or text.lower() == "? for shortcuts":
            out[i] = (MODE.sub(lambda m: STATUS[m[0].lower()], clean(raw)), "36")
        elif text.startswith("⚠ Model ") and "isn't recognized" in text:
            note = clean(raw).replace("⚠ Model ", "⚠ 未识别模型 ").replace(" isn't recognized", "")
            note = note.replace("context assumed to be", "上下文暂按").replace(" tokens", " 词元")
            note = note.replace("update Claude Code, or see the docs", "请更新 Claude Code 或查看文档")
            out[i] = (note, "33")
            if i + 1 < len(lines) and lines[i + 1].strip() == "update Claude Code, or see the docs":
                out[i + 1] = ("  请更新 Claude Code 或查看文档", "33")
        elif re.match(r"^[✻✽✶✢✳·] (Cooked|Worked|Baked|Brewed|Sautéed) for ", text):
            out[i] = (re.sub(r"^(. )\S+ for ", r"\1用时 ", text).replace("done ", "完成于 "), "90")
        elif BORDER.match(text):
            out[i] = (clean(raw), "90")
        i += 1
    return out


def build_frame_diff(
    rows: list[tuple[str, str]],
    last: list[tuple[str, str]],
    width: int,
    no_color: bool = False,
) -> bytes:
    """Build a single atomic synchronized frame update without pre-clearing lines.

    Writing text in-place BEFORE emitting CSI K (erase-to-EOL) and wrapping the
    entire diff in DEC Mode 2026 eliminates mid-line and full-screen flicker.
    """
    chunks: list[str] = []
    for n, (value, color) in enumerate(rows):
        if n < len(last) and rows[n] == last[n]:
            continue
        clipped = clip_cells(value, width)
        # With autowrap disabled the cursor stays on the last cell. CSI K
        # includes that cell, so only erase when a shorter line leaves a tail.
        erase = "\033[K" if cells(clipped) < width else ""
        if color and not no_color and clipped:
            clipped = f"\033[{color}m{clipped}\033[0m"
        chunks.append(f"\033[{n + 1};1H{clipped}{erase}")
    if not chunks:
        return b""
    return (SYNC_BEGIN + "".join(chunks) + SYNC_END).encode("utf-8")


# Private key codes from the outer tmux bindings. The mirror owns a separate
# PTY. Only fixed copy-mode operations can reach the inner tmux server.
SCROLL_KEYS = {
    16: "scroll-up",
    14: "scroll-down",
    21: "page-up",
    4: "page-down",
    20: "history-top",
    12: "cancel",
}


def scroll_actions(keys: bytes) -> list[tuple[str, int]]:
    moves = []
    for byte in keys:
        command = SCROLL_KEYS.get(byte)
        if not command:
            continue
        count = 4 if command.startswith("scroll-") else 1
        if command in ("cancel", "history-top"):
            moves.clear()
        if moves and moves[-1][0] == command:
            count += moves.pop()[1]
        moves.append((command, min(count, 10000)))
    return moves


def scroll(session: str, keys: bytes) -> None:
    target = f"={session}:"
    args = []
    for command, count in scroll_actions(keys):
        if args:
            args.append(";")
        if command in ("scroll-up", "page-up", "history-top"):
            args.extend(["copy-mode", "-e", "-t", target, ";"])
        # -X sends a copy-mode command, never text or keys to the running app.
        args.extend(["send-keys", "-X", "-t", target, "-N", str(count), command])
    if not args:
        return
    try:
        result = subprocess.run(
            ["docker", "exec", "fclaude-sandbox", "/usr/local/bin/enter-dev", "tmux", *args],
            capture_output=True,
            timeout=4,
        )
        if not result.returncode or b"not in a mode" in result.stderr:
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    subprocess.run(["tmux", "display-message", "滚动失败，请检查原生会话"], capture_output=True)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        written += os.write(fd, view[written:])


def _drain_scroll_burst(fd: int, first: bytes, window_sec: float = 0.015) -> bytes:
    """Coalesce rapid trackpad/wheel events into a single docker exec round-trip."""
    buf = bytearray(first)
    deadline = time.monotonic() + window_sec
    while len(buf) < 4096:
        rem = deadline - time.monotonic()
        if rem <= 0:
            break
        if not select.select([fd], [], [], rem)[0]:
            break
        more = os.read(fd, 4096)
        if not more:
            break
        buf.extend(more)
    return bytes(buf)


def format_status_badge(state_path: Path = STATE_FILE, now: float | None = None) -> tuple[str, str]:
    """Read host-local state.json (zero network I/O) and return (text, tmux_fg_color)."""
    now = time.time() if now is None else now
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return "", ""
    except (OSError, ValueError):
        return "", ""

    sb_lang = clean(str(data.get("sandbox_language") or "en-US"))[:12]
    mr_lang = clean(str(data.get("mirror_language") or "zh-CN"))[:12]
    if data.get("translating_now"):
        since = float(data.get("translating_since") or 0.0)
        elapsed = max(0, int(now - since)) if since > 0 else 0
        q = int(data.get("queue_depth") or 0)
        q_note = f" +{q}" if q > 0 else ""
        phase = "重试中" if data.get("retrying") else "翻译中"
        count = int(data.get("translation_count") or 1)
        active = f" ×{count}" if count > 1 else ""
        return f"⏳ {phase} {elapsed}s{active}{q_note}", "colour214"
    if data.get("last_error"):
        return "⚠ 翻译失败 · F8/F6 查看", "colour203"
    lat = float(data.get("last_latency_sec") or 0.0)
    if lat > 0:
        return f"{sb_lang}⇄{mr_lang} · 就绪 ({lat:.1f}s)", "colour114"
    return f"{sb_lang}⇄{mr_lang} · 就绪", "colour114"



def status_format(badge):
    label, color = badge
    compact = label.partition(" · ")[0]
    if "⇄" in compact:
        compact = "⇄".join(code.split("-")[0] for code in compact.split("⇄"))
    # No untrusted format operators inside tmux conditionals.
    compact = re.sub(r"[,#{}]", "", compact)
    wide = label.replace("#", "##").replace(",", "#,").replace("}", "#}")
    return ("#{@activity} · " + f"#[fg={color}]" +
            "#{?#{e|<:#{client_width},104}," + compact + "," + wide + "}  ")


def alerts(previous,items,current):
    old={row["id"]:row for row in previous}
    for item in items:
        prior=old.get(item["id"])
        if not prior:
            continue
        if item.get("attention") and not prior.get("attention"):
            yield item,"approval"
        elif item.get("reply") and item["reply"]!=prior.get("reply"):
            if item.get("failed"):
                yield item,"error"
            elif item["id"]!=current:
                yield item,"done"


def monitor():
    from fclaude import _airlock_api_request as api
    from prism_sessions import session_key
    from prism_editor import load,host_event
    previous=[]
    labels={"approval":"等待授权","error":"翻译失败","done":"回复完成"}
    current=session_key()
    while True:
        try:
            items=api("GET","/api/sessions",session="main")["items"]
            selected=next((r for r in items if r["id"]==current),None)
            if not selected:
                return
            unread=sum(r.get("unread",0) for r in items if r["id"]!=current)
            state=("等待授权" if selected.get("attention") else
                   {"busy":"处理中","closed":"已关闭","unknown":"检查中"}.get(selected["status"],"在线"))
            if unread:
                state+=f" · {unread} 未读"
            for row,code in alerts(previous,items,current):
                note=clean(row["name"])+" · "+labels[code]
                subprocess.run(["tmux","display-message","-d","4000",note.replace("#","##")],capture_output=True)
                if load(AIRLOCK_DIR/"notify.json").get("enabled"):
                    payload=(row["name"]+"\n"+code).encode()
                    host_event(b"NOTE"+len(payload).to_bytes(2,"big")+payload)
            previous=items
        except (OSError,ValueError,KeyError):
            state="连接中断"
        subprocess.run(["tmux","set-option","-g","@activity",state],capture_output=True)
        time.sleep(5)

def serve(pane: str, session: str) -> None:
    import threading
    threading.Thread(target=monitor,daemon=True).start()
    recent = Recent(LOG)
    last: list[tuple[str, str]] = []
    old_size = None
    prev_raw: bytes | None = None
    prev_ver = -1
    last_activity = time.monotonic()
    theme = None

    def style_viewer(*args):
        subprocess.run(["tmux", *args], capture_output=True, timeout=2, check=True)

    last_badge = ("", "")
    last_badge_check = 0.0
    resized = False
    no_color = "NO_COLOR" in os.environ

    def _on_winch(_signum: int, _frame: object) -> None:
        nonlocal resized
        resized = True

    old_winch = signal.signal(signal.SIGWINCH, _on_winch)
    saved = termios.tcgetattr(0)
    tty.setcbreak(0)
    # Enter alt-screen, hide cursor, disable auto-wrap; never issue CSI 2J before first frame.
    _write_all(1, b"\033[?1049h\033[?25l\033[?7l")
    try:
        while True:
            size = shutil.get_terminal_size()
            if resized or size != old_size:
                resized = False
                # Mark all rows dirty without clearing screen -> next frame overwrites atomically (0 flash!)
                last = []
                prev_raw = None
                old_size = size
                last_activity = time.monotonic()

            translations = recent.read()
            try:
                partial = json.loads(STATE_FILE.read_text()).get("partial") or {}
            except (ValueError, OSError):
                partial = {}
            selected = read_theme()
            if selected != theme:
                try:
                    apply_theme(style_viewer, selected)
                    theme = selected
                    last_badge_check = 0.0
                    last = []
                except (OSError, subprocess.SubprocessError):
                    pass
            cur_ver = (recent.version, partial)

            # Gently update outer tmux status-right from local state.json (zero pane redraw / zero network)
            now_mono = time.monotonic()
            if now_mono - last_badge_check >= 0.8:
                last_badge_check = now_mono
                try:
                    badge = format_status_badge(STATE_FILE)
                    if theme == "light":
                        badge = (badge[0], {"colour214": "colour130", "colour203": "colour124",
                                            "colour114": "colour22"}.get(badge[1], badge[1]))
                    if badge != last_badge and badge[0]:
                        subprocess.run(
                            ["tmux", "set-option", "-g", "status-right",
                             status_format(badge)],
                            capture_output=True,
                            timeout=1,
                            check=True,
                        )
                        last_badge = badge
                except (OSError, subprocess.SubprocessError, ValueError, TypeError, OverflowError):
                    # A slow tmux server or incomplete status must not kill the mirror.
                    pass

            try:
                # No -e: never replay untrusted terminal escape sequences.
                result = subprocess.run(
                    ["tmux", "capture-pane", "-p", "-t", pane],
                    capture_output=True,
                    timeout=2,
                    check=True,
                )
                raw = result.stdout
                if raw != prev_raw or cur_ver != prev_ver or not last:
                    lines = raw.decode("utf-8", "replace").split("\n")[: size.lines]
                    rows = render(lines, translations, size.columns)
                    if len(rows) < size.lines:
                        rows.extend([("", "")] * (size.lines - len(rows)))
                    elif len(rows) > size.lines:
                        rows = rows[: size.lines]
                    if partial.get("translated_text"):
                        count = max(2, min(9, size.lines // 2))
                        tail = clean(partial["translated_text"])[-count * size.columns:]
                        lines = [v for v in fit(tail, size.columns, len(tail)+1) if v][1-count:]
                        label = "─ 翻译中 · " + clean(partial["target_lang"])
                        overlay = [(label, "36")] + [(v, "32") for v in lines]
                        rows[-len(overlay):] = overlay
                    rows = [(value, theme_color(color, theme)) for value, color in rows]
                    frame = build_frame_diff(rows, last, size.columns, no_color=no_color)
                    if frame:
                        _write_all(1, frame)
                        last_activity = time.monotonic()
                    last = rows
                    prev_raw = raw
                    prev_ver = cur_ver
            except (OSError, subprocess.SubprocessError):
                rows = [("原生窗口暂时不可用，正在重连…", "33")] + [("", "")] * max(0, size.lines - 1)
                frame = build_frame_diff(rows, last, size.columns, no_color=no_color)
                if frame:
                    _write_all(1, frame)
                last = rows
                prev_raw = None

            # Adaptive poll cadence: 60ms while actively streaming/scrolling, up to 350ms when idle.
            idle_for = time.monotonic() - last_activity
            wait_sec = 0.06 if idle_for < 1.5 else (0.20 if idle_for < 5.0 else 0.35)
            try:
                ready = select.select([0], [], [], wait_sec)[0]
            except InterruptedError:
                # SIGWINCH interrupted select -> repaint immediately!
                continue
            if ready:
                first = os.read(0, 4096)
                if not first:
                    return
                burst = _drain_scroll_burst(0, first)
                scroll(session, burst)
                last_activity = time.monotonic()
    finally:
        signal.signal(signal.SIGWINCH, old_winch)
        termios.tcsetattr(0, termios.TCSANOW, saved)
        _write_all(1, b"\033[?7h\033[?25h\033[?1049l")


if __name__ == "__main__":
    serve(sys.argv[1], sys.argv[2])
