#!/usr/bin/env python3
"""Host-side Semantic Airlock & Studio Console daemon (`127.0.0.1:18083`).

Runs strictly on the host outside gVisor — credentials stay on the host. User-submitted screenshots
are written as private files inside the sandbox.

Features:
  - Dual-Pane Web Studio UI (`airlock_ui.html`) with KaTeX math, GFM tables,
    copyable code blocks, Light/Dark themes, and live SSE updates.
  - Final-output-only outbound translation (skips bash/tool_use/tool_result/thinking).
  - Inbound translation + command passthrough + preview + tmux/headless dispatch.
  - Read-only tmux preview and an opt-in interactive sandbox console.
  - Re-translate any historical card on demand + translator health ping.
  - Live gateway/seccheck ops panel + one-click sandbox unpause (`resume`).
"""

from __future__ import annotations

import argparse
import hashlib
import sqlite3
import http.cookies
import json
import os
import queue
import random
import re
import secrets
import shlex
import signal
import subprocess
import sys
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from airlock_core import (  # noqa: E402
    ClaudeTranscriptWatcher,
    FinalOutputEvent,
    MirrorStore,
    OpenAICompatTranslator,
    TranslationError,
    TransientTranslationError,
    input_language,
    is_passthrough_input,
)

from prism_sessions import (BOOTSTRAP, KEY, MARKER, LANG_ENV, LANG_NAMES, Images, Sessions,
                            language_code, reply_hint, reply_settings)
import studio_console  # noqa: E402

UI_HTML_PATH = SCRIPT_DIR / "airlock_ui.html"

ALLOWED_RAW_KEYS = {
    "y": "y",
    "n": "n",
    "Enter": "Enter",
    "Escape": "Escape",
    "C-c": "C-c",
    "1": "1",
    "2": "2",
    "3": "3",
    "Up": "Up",
    "Down": "Down",
    "Tab": "Tab",
}

_PROMPT_ATTENTION_RE = re.compile(
    r"(Do you want to proceed\?|Allow once|Allow for this session|Yes, and don't ask again|\[[yY]/[nN]\]|Esc to cancel|Press Enter to continue)",
    re.IGNORECASE,
)


def _read_tail_jsonl(path: Path, limit: int = 40) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    out: list[dict[str, Any]] = []
    for raw in lines[-limit * 2 :]:
        if not raw.strip():
            continue
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                out.append(obj)
        except Exception:
            continue
    return out[-limit:]


class SandboxDispatcher:
    """Host-side bridge to fclaude-sandbox (tmux paste/peek, headless claude, pause/resume)."""

    def __init__(self, container: str = "fclaude-sandbox", tmux_session: str = "claude") -> None:
        self.container = container
        self.tmux_session = tmux_session
        self.reply_language = "en-US"
        self._pane_language = ""
        self._cache_lock = threading.Lock()
        self._state_cache: tuple[float, dict[str, Any]] = (0.0, {})
        self._tmux_epoch = 0
        self._tmux_cache: tuple[float, bool] = (0.0, False)

    def _invalidate_cache(self) -> None:
        with self._cache_lock:
            self._state_cache = (0.0, {})
            self._tmux_cache = (0.0, False)
            self._tmux_epoch += 1

    def container_state(self) -> dict[str, Any]:
        now = time.monotonic()
        with self._cache_lock:
            ts, cached = self._state_cache
            if cached and now - ts < 1.0:
                return dict(cached)
        try:
            r = subprocess.run(
                ["docker", "inspect", "-f", "{{.State.Status}}|{{.State.Paused}}|{{.HostConfig.Runtime}}", self.container],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if r.returncode != 0:
                res = {"running": False, "paused": False, "status": "stopped", "runtime": ""}
            else:
                parts = r.stdout.strip().split("|")
                status = parts[0] if len(parts) > 0 else "unknown"
                paused = (parts[1] == "true") if len(parts) > 1 else False
                runtime = parts[2] if len(parts) > 2 else ""
                res = {"running": status == "running", "paused": paused, "status": status, "runtime": runtime}
        except Exception:
            res = {"running": False, "paused": False, "status": "unknown", "runtime": ""}
        with self._cache_lock:
            self._state_cache = (now, res)
        return dict(res)

    def container_running(self) -> bool:
        return bool(self.container_state().get("running"))

    def tmux_attached(self) -> bool:
        now = time.monotonic()
        with self._cache_lock:
            epoch = self._tmux_epoch
            ts, cached = self._tmux_cache
            if ts > 0 and now - ts < 1.0:
                return cached
        try:
            r = subprocess.run(
                [
                    "docker", "exec", self.container,
                    "/usr/local/bin/enter-dev", "tmux", "has-session", "-t", "=" + self.tmux_session,
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            ok = r.returncode == 0
        except Exception:
            ok = False
        with self._cache_lock:
            # A concurrent has-session probe can finish after new-session.
            if epoch == self._tmux_epoch:
                self._tmux_cache = (now, ok)
        return ok

    def _active_pane(self) -> tuple[str, str, str]:
        """Resolve the session's active pane once, then address that exact pane."""
        try:
            r = subprocess.run(
                [
                    "docker", "exec", self.container,
                    "/usr/local/bin/enter-dev", "tmux", "display-message", "-p",
                    "-t", f"={self.tmux_session}:",
                    "#{pane_id}|#{pane_active}|#{pane_dead}|#{pane_in_mode}|#{pane_current_command}|#{pane_pid}|#{PRISM_REPLY_LANGUAGE}",
                ],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise RuntimeError("无法查询 tmux 活动窗格，未发送按键。") from exc
        pane = re.fullmatch(r"(%[0-9]+)\|1\|0\|0\|([^|\r\n]+)\|([1-9][0-9]*)(?:\|([a-zA-Z0-9-]*))?", r.stdout.rstrip("\n"))
        if r.returncode or not pane or not pane[2].strip():
            raise RuntimeError("无法确认 tmux 当前前台程序或窗格状态，未发送按键。")

        # tmux may report the parent bash. With "bash -lc" job control is
        # off, so the foreground group leader can also be the waiting shell.
        # Resolve its sole foreground child, never an arbitrary descendant.
        probe = r"""
            fg=$(ps -o tpgid= -p "$1" | tr -d ' ')
            case "$fg" in ''|0|*[!0-9]*) exit 1;; esac
            exe=$(readlink "/proc/$fg/exe")
            case "$exe" in
                /usr/bin/bash|/usr/bin/dash|/usr/bin/zsh|/usr/bin/ash|/usr/bin/sh)
                    [ "$fg" = "$1" ] || exit 1
                    rows=$(ps -eo pid=,ppid=,pgid=)
                    child=$(printf '%s\n' "$rows" | awk -v p="$fg" '$2==p && $3==p {print $1}')
                    case "$child" in
                        '') printf '%s|%s' "$fg" "${exe##*/}"; exit 0;;
                        *[!0-9]*) exit 1;;
                    esac
                    fg=$child
                    exe=$(readlink "/proc/$fg/exe");;
            esac
            if [ "$exe" = "$(readlink -f /usr/local/bin/claude)" ]; then
                program=claude
            else
                case "$exe" in
                    */claude|*/claude.exe|*/bash|*/dash|*/zsh|*/ash|*/sh) exit 1;;
                esac
                program=${exe##*/}
            fi
            printf '%s|%s' "$fg" "$program"
        """
        try:
            result = subprocess.run(
                ["docker", "exec", self.container, "/usr/local/bin/enter-dev",
                 "sh", "-ec", probe, "foreground", pane[3]],
                capture_output=True, text=True, timeout=5,
            )
        except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
            raise RuntimeError("无法读取前台进程，未发送按键。") from exc
        proc = re.fullmatch(r"([1-9][0-9]*)\|([A-Za-z0-9_+.-]+)", result.stdout)
        if result.returncode or not proc:
            raise RuntimeError("无法确认前台进程，未发送按键。")
        self._pane_language = pane[4] or ""
        return pane[1], proc[2], proc[1]

    def set_reply_language(self, code):
        code = language_code(code)
        if self.tmux_attached():
            # Only sessions launched with our hook have this variable. Keep
            # pre-upgrade panes intact and never type slash commands into them.
            tmux = ["docker", "exec", self.container, "/usr/local/bin/enter-dev", "tmux"]
            try:
                current = subprocess.check_output(
                    [*tmux, "display-message", "-p", "-t", "=" + self.tmux_session + ":",
                     "#{PRISM_REPLY_LANGUAGE}"], stderr=subprocess.DEVNULL, timeout=5)
                if current.strip():
                    subprocess.run([*tmux, "set-environment", "-t", "=" + self.tmux_session,
                                    LANG_ENV, code], check=True, capture_output=True, timeout=5)
            except (OSError, subprocess.SubprocessError) as exc:
                raise RuntimeError("会话回复语言同步失败，请重试") from exc
        self.reply_language = code

    def ensure_tmux(self, launch_claude: bool = False) -> dict[str, Any]:
        self._invalidate_cache()
        if not self.container_running():
            raise RuntimeError(f"Sandbox container '{self.container}' is not running.")
        if self.tmux_attached():
            if not launch_claude:
                return {"created": False, "launched_claude": False, "session": self.tmux_session, "attached": True}
            _, cur_cmd, _ = self._active_pane()
            if cur_cmd == "claude":
                return {
                    "created": False,
                    "launched_claude": False,
                    "already_running_claude": True,
                    "pane_command": cur_cmd,
                    "session": self.tmux_session,
                    "attached": True,
                }
            if cur_cmd in ("bash", "sh", "zsh", "dash", "ash"):
                # A foreground shell can have pending input. Never type into it.
                return {
                    "created": False,
                    "launched_claude": False,
                    "manual_launch_required": True,
                    "pane_command": cur_cmd,
                    "session": self.tmux_session,
                    "attached": True,
                }
            return {
                "created": False,
                "launched_claude": False,
                "busy_command": cur_cmd,
                "session": self.tmux_session,
                "attached": True,
            }
        cmd = [
            "docker", "exec", self.container,
            "/usr/local/bin/enter-dev", "tmux", "new-session", "-d", "-s", self.tmux_session,
        ]
        if launch_claude:
            cmd.extend(["-e", LANG_ENV + "=" + language_code(self.reply_language)])
            settings = reply_settings(self.tmux_session)
            if KEY.fullmatch(self.tmux_session):
                cmd.extend(["python3", "-c", BOOTSTRAP, self.tmux_session, settings])
            else:
                cmd.extend(["bash", "-lc", "claude --settings " + shlex.quote(settings) + " || exec bash"])
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
        if res.returncode != 0:
            raise RuntimeError(f"tmux new-session failed: {res.stderr.strip()}")
        # Discard the negative lookup that led us to create this session.
        self._invalidate_cache()
        return {"created": True, "launched_claude": launch_claude, "session": self.tmux_session, "attached": True}

    def capture_tmux_screen(self, lines: int = 80) -> dict[str, Any]:
        if not self.tmux_attached():
            return {
                "attached": False,
                "session": self.tmux_session,
                "screen": "",
                "needs_attention": False,
                "attention_hint": "",
            }
        res = subprocess.run(
            [
                "docker", "exec", self.container,
                "/usr/local/bin/enter-dev", "tmux", "capture-pane",
                "-t", f"={self.tmux_session}:", "-p", "-S", f"-{max(20, min(5000, lines))}",
            ],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode != 0:
            return {
                "attached": False,
                "session": self.tmux_session,
                "screen": "",
                "needs_attention": False,
                "attention_hint": "",
            }
        raw = res.stdout.rstrip("\n")
        tail_lines = raw.splitlines()[-12:]
        tail_block = "\n".join(tail_lines)
        match = _PROMPT_ATTENTION_RE.search(tail_block)
        return {
            "attached": True,
            "session": self.tmux_session,
            "screen": raw,
            "needs_attention": bool(match),
            "attention_hint": match.group(0) if match else "",
        }

    def unpause_sandbox(self) -> dict[str, Any]:
        self._invalidate_cache()
        res = subprocess.run(["docker", "unpause", self.container], capture_output=True, text=True, timeout=10)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip() or f"Failed to unpause {self.container}")
        return {"container": self.container, "paused": False}

    def send_tmux(self, text: str, submit: bool = True, *, reply_lang=None) -> dict[str, Any]:
        if not self.tmux_attached():
            raise RuntimeError(
                f"沙箱 tmux 会话 '{self.tmux_session}' 尚未启动。可点击上方「启动沙箱 tmux」或在终端运行 `python3 scripts/fclaude.py shell --tmux`。"
            )
        pane_id, command, pid = self._active_pane()
        if command != "claude":
            raise RuntimeError("活动窗格未确认运行 Claude Code，未投递消息。")
        code = reply_lang or self.reply_language
        prefix = ""
        if submit and self._pane_language != code and not is_passthrough_input(text):
            prefix = reply_hint(code) + " "
            text = prefix + text
        buf_name = f"airlock_{secrets.token_hex(4)}"
        load_res = subprocess.run(
            [
                "docker", "exec", "-i", self.container,
                "/usr/local/bin/enter-dev", "tmux", "load-buffer", "-b", buf_name, "-",
            ],
            input=text.encode("utf-8"),
            capture_output=True,
            timeout=10,
        )
        if load_res.returncode != 0:
            raise RuntimeError(f"tmux load-buffer failed: {load_res.stderr.decode('utf-8', errors='replace')}")

        paste_res = subprocess.run(
            [
                "docker", "exec", self.container,
                "/usr/local/bin/enter-dev", "tmux", "paste-buffer", "-p", "-d", "-b", buf_name, "-t", pane_id,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if paste_res.returncode != 0:
            raise RuntimeError(f"tmux paste-buffer failed: {paste_res.stderr}")

        if submit:
            time.sleep(0.15)
            if self._active_pane() != (pane_id, command, pid):
                raise RuntimeError("粘贴后活动窗格或前台程序已切换，未发送 Enter。")
            enter_res = subprocess.run(
                [
                    "docker", "exec", self.container,
                    "/usr/local/bin/enter-dev", "tmux", "send-keys", "-t", pane_id, "Enter",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if enter_res.returncode != 0:
                raise RuntimeError(f"tmux send-keys Enter failed: {enter_res.stderr}")

        return {"mode": "tmux", "session": self.tmux_session, "submitted": submit,
                "reply_prefix": prefix}

    def send_raw_key(self, key: str) -> dict[str, Any]:
        mapped = ALLOWED_RAW_KEYS.get(key)
        if not mapped:
            raise ValueError(f"Unsupported raw key: {key!r}")
        self._invalidate_cache()
        if not self.tmux_attached():
            raise RuntimeError(f"Sandbox tmux session '{self.tmux_session}' is not active.")
        pane_id, command, _ = self._active_pane()
        if command != "claude":
            raise RuntimeError("活动窗格未确认运行 Claude Code（或正处于滚动模式），未发送按键。")
        res = subprocess.run(
            [
                "docker", "exec", self.container,
                "/usr/local/bin/enter-dev", "tmux", "send-keys", "-t", pane_id, mapped,
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if res.returncode != 0:
            raise RuntimeError(f"tmux send-keys failed: {res.stderr}")
        return {"mode": "tmux_key", "key": mapped, "pane_id": pane_id}

    def send_headless_async(self, text: str, resume_session: str = "", *, reply_lang=None) -> dict[str, Any]:
        if not self.container_running():
            raise RuntimeError(f"Sandbox container '{self.container}' is not running.")
        code = language_code(reply_lang or self.reply_language)
        cmd = [
            "docker", "exec", self.container,
            "/usr/local/bin/enter-dev", "claude", "--settings",
            json.dumps({"language": LANG_NAMES.get(code, code)}), "-p", text,
        ]
        if resume_session:
            cmd.extend(["--resume", resume_session])
        else:
            cmd.append("--continue")

        def _worker() -> None:
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

        threading.Thread(target=_worker, daemon=True).start()
        return {"mode": "headless", "dispatched": True}


class AirlockRuntime:
    """Coordinates transcript watching, async translation queue, persistence, ops, and dispatch."""

    def __init__(
        self,
        profile_name: str,
        projects_dir: Path,
        mirror_log: Path,
        translator: OpenAICompatTranslator,
        dispatcher: SandboxDispatcher,
        sandbox_language: str = "en-US",
        mirror_language: str = "zh-CN",
        settle_seconds: float = 2.0,
        idle_flush_seconds: float = 8.0,
        dispatch_jitter_sec: float = 0.0,
        token: str | None = None,
        start_from_end: bool = True,
        logs_dir: Path | None = None,
    ) -> None:
        self.profile_name = profile_name
        self.projects_dir = projects_dir
        self.logs_dir = logs_dir or (mirror_log.parent.parent / "logs")
        self.translator = translator
        self.dispatcher = dispatcher
        self.dispatcher.reply_language = sandbox_language
        self.sandbox_language = sandbox_language
        self.mirror_language = mirror_language
        self.dispatch_jitter_sec = max(0.0, float(dispatch_jitter_sec))
        self.token = token or secrets.token_urlsafe(24)

        self.images = Images()
        self._delivery = threading.Lock()
        self.watch_options = dict(settle_seconds=settle_seconds, idle_flush_seconds=idle_flush_seconds)
        self._partial = {}
        self.store = MirrorStore(mirror_log)
        self.watcher = ClaudeTranscriptWatcher(
            projects_dir=projects_dir,
            settle_seconds=settle_seconds,
            idle_flush_seconds=idle_flush_seconds,
            already_seen_ids=self.store.seen_message_keys,
            start_from_end=start_from_end,
        )
        self._work_q: queue.Queue[FinalOutputEvent] = queue.Queue(maxsize=200)
        self._stop = threading.Event()
        self._children = set()
        self._settling = False
        self._translations: dict[object, float] = {}
        self._retrying: set[object] = set()
        self._last_latency = 0.0
        self._last_error = ""
        self._lock = threading.Lock()
        self._snapshot_lock = threading.Lock()
        self._threads: list[threading.Thread] = []
        self._state_path = mirror_log.parent / "state.json"
        self._write_state_snapshot()

    def configure_languages(self, data):
        # Keep delivery and changes to the same session ordered, including
        # simultaneous requests from the Web console and a Terminal client.
        if not self._delivery.acquire(blocking=False):
            raise ValueError("正在投递消息，请稍后再切换语言")
        try:
            sb = language_code(data.get("sandbox_language", self.sandbox_language))
            mr = language_code(data.get("mirror_language", self.mirror_language))
            if sb != self.sandbox_language:
                self.dispatcher.set_reply_language(sb)
            with self._lock:
                self.sandbox_language, self.mirror_language = sb, mr
            self._write_state_snapshot()
        finally:
            self._delivery.release()

    def _write_state_snapshot(self) -> None:
        """Atomically persist lightweight read-only status for Terminal Studio (0 network I/O)."""
        # Serialize from capture through replace so an older writer cannot
        # publish last. Keep the runtime lock free during filesystem I/O.
        with self._snapshot_lock:
            self._publish_state_snapshot()

    def _publish_state_snapshot(self) -> None:
        with self._lock:
            payload = {
                "ts": round(time.time(), 2),
                "partial": self._partial,
                "translating_now": bool(self._translations),
                "translating_since": round(min(self._translations.values(), default=0.0), 2),
                "translation_count": len(self._translations),
                "retrying": bool(self._retrying),
                "queue_depth": self._work_q.qsize(),
                "tool_steps_skipped": self.watcher.total_tool_steps_skipped,
                "last_latency_sec": self._last_latency,
                "last_error": self._last_error,
                "sandbox_language": self.sandbox_language,
                "mirror_language": self.mirror_language,
            }
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            os.chmod(self._state_path.parent, 0o700)
            tmp = self._state_path.with_suffix(".tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(payload, ensure_ascii=False))
            os.chmod(tmp, 0o600)
            os.replace(tmp, self._state_path)
        except OSError:
            pass

    def start(self) -> None:
        t_watch = threading.Thread(target=self._watch_loop, name="airlock-watcher", daemon=True)
        t_work = threading.Thread(target=self._translate_loop, name="airlock-worker", daemon=True)
        t_watch.start()
        t_work.start()
        self._threads = [t_watch, t_work]

    def stop(self) -> None:
        self._stop.set()
        for child in self._children.copy():
            child.stop()

    def processing(self):
        with self._lock:
            return bool(self._translations or self._settling or self._work_q.unfinished_tasks)

    def _watch_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.images.expire()
                events = self.watcher.poll()
                if events:
                    for ev in events:
                        self._work_q.put_nowait(ev)
                    self._write_state_snapshot()
                self._settling = any(m.stop_reason == "end_turn" and not (m.cancelled or m.emitted or m.has_tool_use)
                                     for m in self.watcher._pending.values())
            except Exception as exc:
                with self._lock:
                    self._last_error = f"watcher: {exc}"
                self._write_state_snapshot()
            self._stop.wait(1.0)

    def _translate_loop(self) -> None:
        while not self._stop.is_set():
            try:
                ev = self._work_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._handle_final_output(ev)
            finally:
                self._work_q.task_done()

    def _translate(self, text: str, target_lang: str, direction: str) -> str:
        """Track overlapping previews, submissions and replies without replaying delivery."""
        job = object()
        start = time.monotonic()
        with self._lock:
            self._translations[job] = time.time()
            self._last_error = ""
        self._write_state_snapshot()
        error = ""
        options = {}
        stream_id = secrets.token_hex(8)

        def progress(value):
            part = {"kind": "translation_progress", "stream_id": stream_id,
                    "direction": direction, "target_lang": target_lang, "translated_text": value}
            with self._lock:
                if not value and self._partial.get("stream_id") != stream_id:
                    return
                self._partial = part if value else {}
            self.store.publish(part)
            self._write_state_snapshot()

        if isinstance(self.translator, OpenAICompatTranslator):
            options["on_progress"] = progress
        try:
            try:
                return self.translator.translate(text, target_lang=target_lang, direction=direction, **options)
            except TransientTranslationError as exc:
                # Leave room for another attempt inside the local API client's timeout.
                if time.monotonic() - start + exc.delay > 6:
                    raise
                with self._lock:
                    self._retrying.add(job)
                self._write_state_snapshot()
                progress("")
                if self._stop.wait(exc.delay):
                    raise
                return self.translator.translate(text, target_lang=target_lang, direction=direction, **options)
        except Exception:
            error = "translation failed"
            raise
        finally:
            progress("")
            with self._lock:
                del self._translations[job]
                self._retrying.discard(job)
                self._last_error = error
                if not error:
                    self._last_latency = round(time.monotonic() - start, 2)
            self._write_state_snapshot()

    def _handle_final_output(self, ev: FinalOutputEvent) -> None:
        t0 = time.monotonic()
        with self._lock:
            target_lang = self.mirror_language
            source_lang = self.sandbox_language
        translated = ""
        status = "ok"
        error_msg = ""
        try:
            if not self.translator.is_configured():
                status = "unconfigured"
                error_msg = "宿主机 .secrets.env 尚未配置 FCLAUDE_TRANSLATE_BASE_URL"
            else:
                translated = self._translate(ev.text, target_lang, "to_mirror")
        except Exception as exc:
            status = "error"
            error_msg = str(exc)
        latency = round(time.monotonic() - t0, 2)

        self.store.append(
            {
                "id": secrets.token_hex(6),
                "kind": "model_final",
                "session_id": ev.session_id,
                "message_id": ev.message_id,
                "stop_reason": ev.stop_reason,
                "tool_steps_skipped": ev.tool_steps_skipped,
                "source_lang": source_lang,
                "target_lang": target_lang,
                "original_text": ev.text,
                "translated_text": translated,
                "status": status,
                "error": error_msg,
                "latency_sec": latency,
            }
        )

    def retranslate_entry(self, entry_id: str = "", message_id: str = "", target_lang: str | None = None) -> dict[str, Any]:
        """Re-translate a stored model_final entry into target_lang (e.g. after switching language or retry)."""
        items = self.store.recent(200)
        found = None
        for item in reversed(items):
            if item.get("kind") != "model_final":
                continue
            if entry_id and item.get("id") == entry_id:
                found = item
                break
            if message_id and item.get("message_id") == message_id:
                found = item
                break
        if found is None:
            raise ValueError("未找到对应的历史回复记录")
        if not self.translator.is_configured():
            raise TranslationError("宿主机 .secrets.env 尚未配置 FCLAUDE_TRANSLATE_BASE_URL")

        lang = (target_lang or self.mirror_language).strip() or "zh-CN"
        t0 = time.monotonic()
        translated = self._translate(str(found.get("original_text") or ""), lang, "to_mirror")
        latency = round(time.monotonic() - t0, 2)
        return self.store.append(
            {
                "id": secrets.token_hex(6),
                "kind": "model_final",
                "retranslated_of": found.get("message_id") or found.get("id") or "",
                "session_id": found.get("session_id", ""),
                "message_id": found.get("message_id", ""),
                "stop_reason": found.get("stop_reason", "end_turn"),
                "tool_steps_skipped": int(found.get("tool_steps_skipped") or 0),
                "source_lang": found.get("source_lang", self.sandbox_language),
                "target_lang": lang,
                "original_text": found.get("original_text", ""),
                "translated_text": translated,
                "status": "ok",
                "error": "",
                "latency_sec": latency,
            }
        )

    def test_translator(self) -> dict[str, Any]:
        if not self.translator.is_configured():
            raise TranslationError("尚未配置翻译 API：请在宿主机 .secrets.env 设置 FCLAUDE_TRANSLATE_BASE_URL / API_KEY / MODEL")
        sample = "Check `git status` and prove $e^{i\\pi} + 1 = 0$."
        t0 = time.monotonic()
        out = self.translator.translate(sample, target_lang=self.mirror_language, direction="to_mirror")
        return {
            "ok": True,
            "model": self.translator.cfg.model if not self.translator.cfg.mock_mode else "mock",
            "latency_sec": round(time.monotonic() - t0, 2),
            "sample_in": sample,
            "sample_out": out,
        }

    def translate_inbound(self, text: str, sandbox_lang: str | None = None) -> dict[str, Any]:
        lang = (sandbox_lang or self.sandbox_language).strip() or "en-US"
        self.images.resolve(text)
        text = MARKER.sub("", text).strip()
        if not text or is_passthrough_input(text):
            return {
                "original_text": text,
                "translated_text": text,
                "passthrough": True,
                "target_lang": lang,
                "latency_sec": 0.0,
            }
        t0 = time.monotonic()
        translated = self._translate(text, lang, "to_sandbox")
        return {
            "original_text": text,
            "translated_text": translated,
            "passthrough": False,
            "target_lang": lang,
            "latency_sec": round(time.monotonic() - t0, 2),
        }

    def submit_once(self, request_id, **fields):
        """One durable claim per explicit user action, scoped to this session."""
        if request_id is None:  # compatibility with existing CLI clients
            if not self._delivery.acquire(blocking=False):
                raise ValueError("本会话有消息正在投递，请核对后再试")
            try:
                return self.dispatch_inbound(**fields)
            finally:
                self._delivery.release()
        if not isinstance(request_id, str) or not re.fullmatch("[a-f0-9]{32}", request_id):
            raise ValueError("提交编号无效")
        digest = hashlib.sha256(json.dumps(fields, sort_keys=True).encode()).hexdigest()
        if not self._delivery.acquire(blocking=False):
            raise ValueError("本会话有消息正在投递，请核对后再试")
        try:
            path = self.store.log_path.with_name("delivery.sqlite3")
            path.touch(mode=0o600, exist_ok=True)
            db = sqlite3.connect(path)
            try:
                db.execute("CREATE TABLE IF NOT EXISTS receipts (id TEXT PRIMARY KEY, digest TEXT, result TEXT)")
                old = db.execute("SELECT digest,result FROM receipts WHERE id=?", (request_id,)).fetchone()
                if old:
                    if old[0] != digest:
                        raise ValueError("提交内容已改变，请重新核对")
                    if not old[1]:
                        raise ValueError("上次投递结果未知，未重发。请先核对原生终端")
                    return {"id": old[1], "duplicate": True}

                # Commit before crossing the irreversible tmux/headless boundary.
                def claim():
                    with db:
                        db.execute("INSERT INTO receipts VALUES (?,?,NULL)", (request_id, digest))

                result = self.dispatch_inbound(**fields, before_delivery=claim)
                with db:
                    db.execute("UPDATE receipts SET result=? WHERE id=?", (result["id"], request_id))
                return result
            finally:
                db.close()
        except (sqlite3.Error, OSError) as exc:
            raise RuntimeError("无法确认投递状态，请先核对原生终端") from exc
        finally:
            self._delivery.release()

    def dispatch_inbound(
        self,
        original_text: str,
        translated_text: str | None = None,
        mode: str = "tmux",
        sandbox_lang: str | None = None,
        before_delivery=None,
    ) -> dict[str, Any]:
        if sandbox_lang is not None:
            language_code(sandbox_lang)
        images = self.images.resolve(original_text)
        if images and mode != "tmux":
            raise ValueError("截图仅支持交互会话")
        if mode == "headless" and KEY.fullmatch(self.dispatcher.tmux_session):
            raise ValueError("独立会话仅支持 tmux 交互")
        if translated_text is None:
            tr = self.translate_inbound(original_text, sandbox_lang=sandbox_lang)
            final_text = tr["translated_text"]
            passthrough = tr["passthrough"]
            latency = tr["latency_sec"]
            lang = tr["target_lang"]
        else:
            final_text = translated_text
            passthrough = is_passthrough_input(original_text)
            latency = 0.0
            lang = (sandbox_lang or self.sandbox_language).strip() or "en-US"

        if self.dispatch_jitter_sec > 0 and not passthrough:
            time.sleep(random.uniform(0.2, self.dispatch_jitter_sec))

        if mode == "tmux":
            if images:
                refs = self.images.deliver(self.dispatcher.container, images)
                final_text = (refs + " " + final_text).strip()
            if before_delivery:
                before_delivery()
            options = {"reply_lang": lang} if lang != self.sandbox_language else {}
            dispatch_res = self.dispatcher.send_tmux(final_text, submit=True, **options)
        elif mode == "headless":
            if before_delivery:
                before_delivery()
            dispatch_res = self.dispatcher.send_headless_async(final_text, reply_lang=lang)
        else:
            if before_delivery:
                before_delivery()
            dispatch_res = {"mode": "preview_only"}

        return self.store.append(
            {
                "id": secrets.token_hex(6),
                "kind": "user_inbound",
                "passthrough": passthrough,
                "source_lang": input_language(original_text, self.mirror_language),
                "target_lang": lang,
                "original_text": original_text,
                "translated_text": final_text,
                "dispatch": dispatch_res,
                "latency_sec": latency,
            }
        )

    def ops_snapshot(self) -> dict[str, Any]:
        sb = self.dispatcher.container_state()
        audit_items = _read_tail_jsonl(self.logs_dir / "audit.jsonl", limit=30)
        beh_items = _read_tail_jsonl(self.logs_dir / "behavior.jsonl", limit=40)
        violations = [b for b in beh_items if b.get("kind") == "behavior_violation"]
        return {
            "sandbox": sb,
            "recent_audit": list(reversed(audit_items[-20:])),
            "recent_behavior": list(reversed(beh_items[-20:])),
            "violations": list(reversed(violations[-15:])),
        }

    def status_snapshot(self) -> dict[str, Any]:
        with self._lock:
            translating = bool(self._translations)
            since = min(self._translations.values(), default=0.0)
            translating_elapsed = round(time.time() - since, 1) if translating else 0.0
            last_err = self._last_error
            sb_lang = self.sandbox_language
            mr_lang = self.mirror_language
        sb = self.dispatcher.container_state()
        base = self.translator.cfg.base_url
        masked_host = urlparse(base).netloc if base else ""
        return {
            "profile": self.profile_name,
            "sandbox_language": sb_lang,
            "mirror_language": mr_lang,
            "final_output_only": True,
            "translator_configured": self.translator.is_configured(),
            "translator_model": self.translator.cfg.model if not self.translator.cfg.mock_mode else "mock",
            "translator_host": masked_host or ("mock" if self.translator.cfg.mock_mode else ""),
            "sandbox_running": sb["running"],
            "sandbox_paused": sb["paused"],
            "sandbox_runtime": sb["runtime"],
            "tmux_session": self.dispatcher.tmux_session,
            "tmux_attached": self.dispatcher.tmux_attached(),
            "queue_depth": self._work_q.qsize(),
            "translating_now": translating,
            "translating_elapsed_sec": translating_elapsed,
            "tool_steps_skipped_total": self.watcher.total_tool_steps_skipped,
            "last_error": last_err,
        }


def _load_ui_html() -> bytes:
    if UI_HTML_PATH.is_file():
        return UI_HTML_PATH.read_bytes()
    return b"<!doctype html><meta charset=utf-8><title>fclaude Airlock</title><h1>airlock_ui.html missing</h1>"


def make_handler(runtime: AirlockRuntime, bind_port: int) -> type[BaseHTTPRequestHandler]:
    console = studio_console.Console()
    network = None
    if getattr(runtime, "profile_name", "") == "prism-standard":
        from prism_network import Gate, MESSAGES
        network = Gate()
        network.start()
    sessions = Sessions(runtime) if isinstance(runtime, AirlockRuntime) else None
    tickets: dict[str, float] = {}
    ticket_lock = threading.Lock()
    allowed_origins = {
        f"http://127.0.0.1:{bind_port}",
        f"http://localhost:{bind_port}",
    }

    class AirlockHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _is_authenticated(self) -> tuple[bool, bool]:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            q_tok = (qs.get("token") or [""])[0]
            if q_tok and secrets.compare_digest(q_tok, runtime.token):
                return True, True
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer ") and secrets.compare_digest(auth[7:].strip(), runtime.token):
                return True, False
            cookie_hdr = self.headers.get("Cookie", "")
            if cookie_hdr:
                jar = http.cookies.SimpleCookie()
                try:
                    jar.load(cookie_hdr)
                    morsel = jar.get("fclaude_airlock")
                    if morsel and secrets.compare_digest(morsel.value, runtime.token):
                        return True, False
                except Exception:
                    pass
            return False, False

        def _send_json(self, code: int, payload: dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _scope(self, parsed):
            keys = parse_qs(parsed.query, keep_blank_values=True).get("session", ["main"])
            if len(keys) != 1:
                raise ValueError("无效会话")
            key = keys[0]
            return key, runtime if key == "main" else sessions.get(key)

        def _read_json(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or "0")
            if length < 0 or length > (12 if urlparse(self.path).path == "/api/image" else 2) * 1024 * 1024:
                self.close_connection = True
                raise ValueError("Payload too large")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            obj = json.loads(raw.decode("utf-8"))
            if not isinstance(obj, dict):
                raise ValueError("Expected JSON object")
            return obj

        def do_GET(self) -> None:  # noqa: N802
            ok, from_query = self._is_authenticated()
            parsed = urlparse(self.path)
            if parsed.path == "/console":
                ticket = (parse_qs(parsed.query).get("ticket") or [""])[0]
                if ticket:
                    with ticket_lock:
                        ok = tickets.pop(ticket, 0) > time.monotonic()
                    from_query = ok
            if not ok:
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized: valid token required"})
                return

            if parsed.path == "/" or parsed.path in studio_console.ASSETS:
                if from_query:
                    self.send_response(HTTPStatus.FOUND)
                    self.send_header("Set-Cookie", f"fclaude_airlock={runtime.token}; HttpOnly; SameSite=Strict; Path=/")
                    self.send_header("Location", parsed.path)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if parsed.path in studio_console.ASSETS:
                    studio_console.serve_asset(self, parsed.path)
                    return
                body = _load_ui_html()
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
                return

            try:
                key, active = self._scope(parsed)
            except ValueError as exc:
                self._send_json(400, {"error": str(exc)})
                return
            if parsed.path == "/api/sessions":
                self._send_json(200, {"items": sessions.items(), "selected": key})
                return

            if parsed.path == "/api/status":
                snapshot = active.status_snapshot()
                if network:
                    snapshot.update(network=network.state, network_message=MESSAGES[network.state])
                self._send_json(HTTPStatus.OK, snapshot)
                return

            if parsed.path == "/api/ops":
                self._send_json(HTTPStatus.OK, active.ops_snapshot())
                return

            if parsed.path == "/api/tmux-screen":
                qs = parse_qs(parsed.query)
                raw = qs.get("lines", ["80"])[0]
                lines = int(raw) if re.fullmatch(r"[0-9]{1,5}", raw) else 80
                self._send_json(HTTPStatus.OK, active.dispatcher.capture_tmux_screen(lines=lines))
                return

            if parsed.path == "/api/history":
                qs = parse_qs(parsed.query)
                raw = qs.get("limit", ["80"])[0]
                limit = min(200, max(1, int(raw))) if re.fullmatch(r"[0-9]{1,5}", raw) else 80
                before = qs.get("before", [""])[0]
                if before:
                    items = active.store.older(before, limit)
                else:
                    items = active.store.recent(limit)
                self._send_json(HTTPStatus.OK, {"items": items})
                return

            if parsed.path == "/api/events":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                sub = active.store.subscribe()
                try:
                    for item in active.store.recent(80) + [active._partial or {"kind":"translation_progress","translated_text":""}]:
                        chunk = f"data: {json.dumps(item, ensure_ascii=False)}\n\n".encode("utf-8")
                        self.wfile.write(chunk)
                    self.wfile.flush()
                    while not active._stop.is_set():
                        try:
                            ev = sub.get(timeout=15.0)
                            chunk = f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8")
                            self.wfile.write(chunk)
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    active.store.unsubscribe(sub)
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

        def do_POST(self) -> None:  # noqa: N802
            ok, from_query = self._is_authenticated()
            if not ok:
                self.close_connection = True
                self._send_json(HTTPStatus.UNAUTHORIZED, {"error": "Unauthorized"})
                return
            origin = self.headers.get("Origin", "")
            if origin and origin not in allowed_origins:
                self.close_connection = True
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "Forbidden Origin"})
                return

            parsed = urlparse(self.path)
            if parsed.path == "/api/console" and (
                from_query or origin not in allowed_origins or origin != "http://" + self.headers.get("Host", "")
                or self.headers.get("X-Studio-Console") != "1"
                or self.headers.get_content_type() != "application/json"
            ):
                self.close_connection = True
                self._send_json(HTTPStatus.FORBIDDEN, {"error": "控制台仅接受同源页面请求"})
                return
            try:
                data = self._read_json()
                if parsed.path == "/api/console-link":
                    # Only the host CLI can mint a short-lived, single-use browser link.
                    if origin or not secrets.compare_digest(self.headers.get("Authorization", ""),
                                                            "Bearer " + runtime.token):
                        self._send_json(403, {"error": "Host authorization required"})
                        return
                    ticket = secrets.token_urlsafe(24)
                    with ticket_lock:
                        tickets.clear()
                        tickets[ticket] = time.monotonic() + 60
                    self._send_json(200, {"ticket": ticket})
                    return
                key, active = self._scope(parsed)
                if network:
                    if parsed.path == "/api/network":
                        self._send_json(200, {"network": network.check(force=True)})
                        return
                    if (parsed.path in ("/api/tmux-ensure", "/api/send")
                            or (parsed.path == "/api/console" and data.get("op") == "open")
                            or (parsed.path == "/api/sessions" and data.get("op") in ("restore", "create", "new"))):
                        network.require()
                if parsed.path == "/api/sessions":
                    host_cli = secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + runtime.token)
                    if (from_query or self.headers.get_content_type() != "application/json"
                            or not (host_cli or (origin and origin == "http://" + self.headers.get("Host", "")))):
                        self._send_json(403, {"error": "会话管理仅接受本机命令或同源页面请求"})
                        return
                    self._send_json(200, sessions.update(key, data))
                    return
                if parsed.path == "/api/tmux-ensure":
                    self._send_json(200, sessions.ensure(key, bool(data.get("launch_claude"))))
                    return
                if parsed.path == "/api/console":
                    if sessions and data.get("op") == "input":
                        with sessions.using(key, active):
                            console.handle(self, active, data)
                    else:
                        console.handle(self, active, data)
                    return
                with sessions.using(key, active):
                    self._post_active(active, parsed, data)
            except (TranslationError, RuntimeError, ValueError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

        def _post_active(self, active, parsed, data):
            if parsed.path == "/api/image-info":
                self._send_json(200, {"items":active.images.describe(str(data.get("markers") or ""))})
                return
            if parsed.path == "/api/image":
                self._send_json(200, active.images.add(str(data.get("png") or "")))
                return
            if parsed.path == "/api/config":
                active.configure_languages(data)
                self._send_json(HTTPStatus.OK, active.status_snapshot())
                return

            if parsed.path == "/api/translate":
                text = str(data.get("text") or "")
                sb_lang = data.get("sandbox_language")
                res = active.translate_inbound(text, sandbox_lang=str(sb_lang) if sb_lang else None)
                self._send_json(HTTPStatus.OK, res)
                return

            if parsed.path == "/api/send":
                text = str(data.get("text") or "")
                translated = data.get("translated_text")
                mode = str(data.get("mode") or "tmux")
                sb_lang = data.get("sandbox_language")
                entry = active.submit_once(data.get("request_id"),
                    original_text=text,
                    translated_text=str(translated) if translated is not None else None,
                    mode=mode,
                    sandbox_lang=str(sb_lang) if sb_lang else None,
                )
                self._send_json(HTTPStatus.OK, entry)
                return

            if parsed.path == "/api/retranslate":
                entry = active.retranslate_entry(
                    entry_id=str(data.get("id") or ""),
                    message_id=str(data.get("message_id") or ""),
                    target_lang=str(data["mirror_language"]) if data.get("mirror_language") else None,
                )
                self._send_json(HTTPStatus.OK, entry)
                return

            if parsed.path == "/api/test-translator":
                self._send_json(HTTPStatus.OK, active.test_translator())
                return

            if parsed.path == "/api/raw-key":
                key = str(data.get("key") or "")
                self._send_json(HTTPStatus.OK, active.dispatcher.send_raw_key(key))
                return

            if parsed.path == "/api/resume":
                self._send_json(HTTPStatus.OK, active.dispatcher.unpause_sandbox())
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found"})

    return AirlockHandler


class AirlockServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def main() -> None:
    p = argparse.ArgumentParser(description="fclaude host-side Semantic Airlock & Studio Console daemon")
    p.add_argument("--profile-name", default="tw-res-dev")
    p.add_argument("--projects-dir", required=True, help="Host path to sandbox .claude/projects dir")
    p.add_argument("--mirror-log", required=True, help="Host path to airlock mirror.jsonl")
    p.add_argument("--token-file", required=True, help="Host path to write auth token (chmod 600)")
    p.add_argument("--bind-host", default="127.0.0.1")
    p.add_argument("--bind-port", type=int, default=18083)
    p.add_argument("--sandbox-language", default="en-US")
    p.add_argument("--mirror-language", default="zh-CN")
    p.add_argument("--settle-seconds", type=float, default=2.0)
    p.add_argument("--idle-flush-seconds", type=float, default=8.0)
    p.add_argument("--dispatch-jitter-sec", type=float, default=0.0)
    p.add_argument("--container", default="fclaude-sandbox")
    p.add_argument("--tmux-session", default="claude")
    p.add_argument("--reuse-login", action="store_true", help="Keep the existing local login during a rolling update")
    args = p.parse_args()

    token = secrets.token_urlsafe(24)
    token_path = Path(args.token_file)
    if args.reuse_login:
        info = token_path.lstat()
        if token_path.is_symlink() or not token_path.is_file() or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise RuntimeError("Unsafe local login file")
        token = token_path.read_text().strip()
        if not re.fullmatch(r"[a-zA-Z0-9_-]{32,}", token):
            raise RuntimeError("Invalid local login file")
    token_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(token_path.parent, 0o700)

    translator = OpenAICompatTranslator.from_env()
    dispatcher = SandboxDispatcher(container=args.container, tmux_session=args.tmux_session)
    # Keep the main session's preference on a console-only restart, as for
    # named sessions. A missing or incomplete snapshot uses the profile.
    try:
        saved = json.loads(Path(args.mirror_log).with_name("state.json").read_text())
        sb, mr = language_code(saved["sandbox_language"]), language_code(saved["mirror_language"])
    except (OSError, ValueError, TypeError, KeyError):
        sb, mr = args.sandbox_language, args.mirror_language
    runtime = AirlockRuntime(
        profile_name=args.profile_name,
        projects_dir=Path(args.projects_dir),
        mirror_log=Path(args.mirror_log),
        translator=translator,
        dispatcher=dispatcher,
        sandbox_language=sb,
        mirror_language=mr,
        settle_seconds=args.settle_seconds,
        idle_flush_seconds=args.idle_flush_seconds,
        dispatch_jitter_sec=args.dispatch_jitter_sec,
        token=token,
    )
    # Bind listening socket BEFORE writing token_file so callers only see readiness after bind succeeds.
    server = AirlockServer((args.bind_host, args.bind_port), make_handler(runtime, args.bind_port))
    runtime.start()

    if not args.reuse_login:
        fd = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as tf:
            tf.write(token + "\n")
        os.chmod(token_path, 0o600)

    def _handle_sig(_signum: int, _frame: Any) -> None:
        runtime.stop()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    # Never print the live bearer token to stdout or log files (stored exclusively in chmod-0600 token_file)
    print(f"[airlock] Listening on http://{args.bind_host}:{args.bind_port} (token file: {token_path})", flush=True)
    try:
        server.serve_forever()
    finally:
        runtime.stop()
        server.server_close()


if __name__ == "__main__":
    main()
