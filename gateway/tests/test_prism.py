"""Prism clipboard, isolated sessions and streaming. No live account required."""
import base64
import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from airlock_server import AirlockRuntime, SandboxDispatcher
from airlock_core import OpenAICompatTranslator, TranslatorConfig, TranslationError
from prism_sessions import Images, Sessions, session_dir, reply_settings
from prism_images import image_part, tool_output
from studio_mac import LocalPaste, receive_copy

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="


class PrismTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.tr = OpenAICompatTranslator(TranslatorConfig(base_url="https://example.invalid", wire_api="responses"))
        self.main = self.runtime()
        self.addCleanup(self.main.stop)

    def runtime(self):
        return AirlockRuntime("fixture", self.root/"config/projects", self.root/"mirror.jsonl",
                              self.tr, SandboxDispatcher())

    def new_index(self):
        index = Sessions(self.main)
        key = index.update("main", {"op": "new", "name": "项目甲"})["id"]
        return index, key

    def test_primary_protection_is_by_id_even_after_rename(self):
        index = Sessions(self.main)
        index.update("main", {"op": "rename", "name": "重要"})
        with mock.patch.object(index, "_sandbox") as run:
            for op in ("close", "restore", "prepare_delete", "delete"):
                with self.assertRaisesRegex(ValueError, "保护"):
                    index.update("main", {"op": op, "name": "重要"})
            run.assert_not_called()
        restored = self.runtime()
        self.addCleanup(restored.stop)
        self.assertEqual(Sessions(restored).names["main"], "重要")

    def test_language_change_is_per_session_and_mirror_only_is_local(self):
        sessions, key = self.new_index()
        other = sessions.get(key)
        with mock.patch.object(other.dispatcher, "tmux_attached", return_value=True), \
             mock.patch("subprocess.check_output", return_value=b"en-US\n"), \
             mock.patch("subprocess.run") as call:
            other.configure_languages({"sandbox_language":"ja-JP", "mirror_language":"zh-TW"})
            self.assertEqual(call.call_args.args[0][-5:],
                             ["set-environment", "-t", "="+key, "PRISM_REPLY_LANGUAGE", "ja-JP"])
            other.configure_languages({"mirror_language":"zh-CN"})
            self.assertEqual(call.call_count, 1)
            self.assertEqual(other.sandbox_language, "ja-JP")
            self.assertEqual(self.main.sandbox_language, "en-US")
            with self.assertRaises(ValueError):
                other.configure_languages({"sandbox_language":"en-US\nother"})
            call.side_effect = subprocess.CalledProcessError(1, "tmux")
            with self.assertRaises(RuntimeError):
                other.configure_languages({"sandbox_language":"de-DE"})
            self.assertEqual(other.sandbox_language, "ja-JP")

    def test_reply_language_hook_only_reads_its_own_tmux_locale(self):
        key = "prism-123456abcdef"
        settings = json.loads(reply_settings(key))
        cmd = settings["hooks"]["UserPromptSubmit"][0]["hooks"][0]["command"]
        tmux = self.root / "tmux"
        tmux.write_text('#!/bin/sh\n[ "$3" = "='+key+'" ] && [ "$4" = PRISM_REPLY_LANGUAGE ] || exit 1\n'
                        'printf "PRISM_REPLY_LANGUAGE=%s\\n" "$LOCALE_FIXTURE"\n')
        tmux.chmod(0o700)
        for code, expected in [("zh-TW","Traditional Chinese"),("ja-JP","Japanese"),
                               ("en-US","American English"),("de-DE","German"),("bad;x","")]:
            out = subprocess.check_output(["sh", "-c", cmd], text=True, input="user content",
                     env=dict(os.environ, PATH=str(self.root)+os.pathsep+os.environ["PATH"],LOCALE_FIXTURE=code))
            self.assertNotIn("user content", out)
            if expected:
                self.assertIn(expected, out)
            else:
                self.assertEqual(out, "")

    def test_older_panes_language_hint_and_passthrough(self):
        from terminal_mirror import pairs, key
        disp = self.main.dispatcher
        with mock.patch.object(disp, "tmux_attached", return_value=True), \
             mock.patch.object(disp, "_active_pane", return_value=("%3","claude","12")), \
             mock.patch("subprocess.run",return_value=subprocess.CompletedProcess([],0)) as cmd, \
             mock.patch("time.sleep"):
            for text in ("/help", "y", "!pwd", "```sh\nls\n```"):
                cmd.reset_mock()
                disp.send_tmux(text)
                self.assertEqual(cmd.call_args_list[0].kwargs["input"], text.encode())
            cmd.reset_mock()
            row = self.main.dispatch_inbound("你好", translated_text="Hello")
            delivered = cmd.call_args_list[0].kwargs["input"].decode()
            self.assertIn("American English", delivered)
            self.assertEqual(row["translated_text"],"Hello")
            self.assertEqual(pairs([row])[("user",key(delivered))],"你好")
            disp._pane_language = "en-US"
            cmd.reset_mock()
            disp.send_tmux("Hello")
            self.assertEqual(cmd.call_args_list[0].kwargs["input"], b"Hello")

    def test_busy_and_failed_inspection_prevent_close(self):
        index, key = self.new_index()
        rt = index.get(key)
        with mock.patch.object(index, "_sandbox", side_effect=RuntimeError):
            self.assertEqual(index.items()[1]["status"], "unknown")
            with self.assertRaisesRegex(ValueError, "无法确认"):
                index.update(key, {"op":"close"})
        live = {key: {"status":"running", "identity":"$1:%1:42"}}
        with mock.patch.object(index, "_probe", return_value=live), mock.patch.object(index, "_sandbox") as run:
            self.assertTrue(index.items()[0]["protected"])
            with index.using(key, rt):
                self.assertEqual(index.items()[1]["status"], "busy")
                with self.assertRaisesRegex(ValueError, "正在处理"):
                    index.update(key, {"op":"close"})
            rt._settling = True
            self.assertEqual(index.items()[1]["status"], "busy")
            rt._settling = False
            live[key]["status"] = "busy"
            with self.assertRaisesRegex(ValueError, "正在处理"):
                index.update(key, {"op":"close"})
            run.assert_not_called()

    def test_close_is_exact_and_preserves_history_restore_is_idempotent(self):
        index, key = self.new_index()
        rt = index.get(key)
        rt.store.append({"kind": "fixture"})
        live = {key: {"status":"running", "identity":"$1:%1:42"}}
        with mock.patch.object(index, "_probe", side_effect=[live, live, {}, {}, live, live]), \
             mock.patch.object(index, "_sandbox") as run, mock.patch.object(rt.dispatcher, "ensure_tmux") as ensure:
            with self.assertRaisesRegex(ValueError, "先关闭"):
                index.update(key, {"op":"prepare_delete"})
            index.update(key, {"op":"close"})
            self.assertEqual(run.call_args.args[1:], ("--close", key, "$1:%1:42"))
            for _ in range(2):
                index.update(key, {"op":"restore"})
            ensure.assert_called_once_with(launch_claude=True)
            self.assertEqual(rt.store.recent()[0]["kind"], "fixture")

    def test_delete_requires_fresh_confirmation_and_correct_name(self):
        index, key = self.new_index()
        with mock.patch.object(index, "_probe", return_value={}), mock.patch.object(index, "_sandbox") as remove:
            def check(name, challenge):
                with self.assertRaisesRegex(ValueError, "确认"):
                    index.update(key, {"op":"delete","name":name,"challenge":challenge})
            check("项目甲", "")
            code = index.update(key, {"op":"prepare_delete"})["challenge"]
            check("项目乙", code)
            check("项目甲", code)
            code = index.update(key, {"op":"prepare_delete"})["challenge"]
            with mock.patch("prism_sessions.time.monotonic", return_value=time.monotonic()+100):
                check("项目甲", code)
            code = index.update(key, {"op":"prepare_delete"})["challenge"]
            index.update(key, {"op":"rename","name":"新名"})
            check("新名", code)
            remove.assert_not_called()

    def test_delete_stops_only_target_and_cannot_recreate_logs(self):
        index, key = self.new_index()
        rt = index.get(key)
        sibling = index.update("main", {"op":"new", "name":"另一个"})["id"]
        for env in (self.main, rt, index.get(sibling)):
            env.store.append({"kind":"fixture"})
        with mock.patch.object(index, "_probe", return_value={}), mock.patch.object(index, "_sandbox") as remove:
            ticket = index.update(key, {"op":"prepare_delete"})
            index.update(key, dict(ticket, op="delete"))
            self.assertEqual(remove.call_args.args[1:], (key,))
        self.assertTrue(rt._stop.is_set())
        self.assertFalse(rt.store.log_path.parent.exists())
        self.assertNotIn(key, json.loads(index.path.read_text()))
        with self.assertRaises(ValueError), index.using(key, rt):
            self.fail("stale request")
        for env in (self.main, index.get(sibling)):
            self.assertFalse(env._stop.is_set())
            self.assertTrue(env.store.log_path.exists())

    def test_failed_cleanup_keeps_session_retryable(self):
        index, key = self.new_index()
        with mock.patch.object(index, "_probe", return_value={}), \
             mock.patch.object(index, "_sandbox", side_effect=RuntimeError):
            ticket = index.update(key, {"op":"prepare_delete"})
            with self.assertRaisesRegex(RuntimeError, "重试"):
                index.update(key, dict(ticket, op="delete"))
        self.assertFalse(index.get(key)._stop.is_set())
        self.assertIn(key, json.loads(index.path.read_text()))

    def test_terminal_picker_confirmation_and_target(self):
        import types
        import studio_terminal as tui
        key = "prism-" + "a"*12
        items = [{"id":"main", "protected":True, "name":"主会话","status":"running"},
                 {"id":key, "protected":False, "name":"项目甲","status":"closed"}]
        api = mock.Mock(return_value={"items":items, "challenge":"fixture", "name":"项目甲"})
        with mock.patch.dict(sys.modules, {"fclaude":types.SimpleNamespace(_airlock_api_request=api)}), \
             mock.patch("builtins.print"), mock.patch("builtins.input", side_effect=["d 2","y","项目甲"]):
            tui.choose_session()
            self.assertEqual([call.args[2]["op"] for call in api.call_args_list[1:]], ["prepare_delete","delete"])
            self.assertEqual(api.call_args.kwargs["session"], key)
            with self.assertRaisesRegex(ValueError, "保护"):
                tui.choose_session(":close 1")

    def test_terminal_theme_is_private_and_preserves_panes(self):
        import studio_terminal as tui
        path = self.root / "terminal-theme"
        with mock.patch.object(tui, "THEME_PATH", path):
            self.assertEqual(tui.read_theme(), "default")
            tui.toggle_theme()
            self.assertEqual(tui.read_theme(), "light")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            self.assertEqual(tui.theme_color("1;32", "light"), "1;38;5;22")
            calls = []
            tui.apply_theme(lambda *args: calls.append(args), "light")
            self.assertEqual(len(calls), 1)
            self.assertNotIn("send-keys", calls[0])
            self.assertIn("window-active-style", calls[0])
            self.assertIn("window-style", calls[0])
            self.assertIn("fg=colour235,bg=colour231", calls[0])
            tui.toggle_theme()
            self.assertEqual(tui.read_theme(), "dark")
            path.write_text("#(bad)")
            self.assertEqual(tui.read_theme(), "default")

    def test_session_restore_and_routing(self):
        sessions = Sessions(self.main)
        key = sessions.update("main", {"name":"测试", "op":"new"})["id"]
        other = sessions.get(key)
        self.assertNotEqual(other.projects_dir, self.main.projects_dir)
        self.assertFalse(other.projects_dir.is_relative_to(self.main.projects_dir))
        self.assertEqual(other.dispatcher.tmux_session, key)
        self.assertEqual(self.main.dispatcher.tmux_session, "claude")
        other.store.append({"kind":"fixture"})
        self.assertEqual(self.main.store.recent(), [])
        other.mirror_language = "ja-JP"
        other._write_state_snapshot()
        sessions.update(key, {"name":"已改名", "op":"rename"})
        self.main.stop()
        restored = self.runtime()
        self.addCleanup(restored.stop)
        index = Sessions(restored)
        self.assertEqual(index.items()[1]["name"], "已改名")
        self.assertEqual(index.get(key).mirror_language, "ja-JP")
        self.assertEqual(index.get(key).store.recent()[0]["kind"], "fixture")
        with mock.patch.dict(os.environ, PRISM_SESSION=key):
            self.assertEqual(session_dir(self.root), other.store.log_path.parent)

    def test_no_unknown_session_fallback_or_tmux_interpolation(self):
        sessions = Sessions(self.main)
        for invalid in ["../outside", "#(cmd)", "x; y", "", "主会话", "a"*25]:
            with self.assertRaises(ValueError):
                sessions.update("main", {"name":invalid,"op":"new"})
            with self.assertRaises(ValueError):
                sessions.get(invalid)
        with mock.patch.dict(os.environ, PRISM_SESSION="../outside"), self.assertRaises(ValueError):
            session_dir(self.root)

    def test_mirror_repairs_escaped_lines_without_rewriting_code(self):
        from airlock_core import restore_line_breaks, MirrorStore
        original = "1. **RX**\n2. **KT**\n3. **NP**\n\nTotal 9"
        escaped = r"1. **RX**\n2. **KT**\n3. **NP**\n\n合計 9"
        fixed = escaped.replace(r"\n", "\n")
        self.assertEqual(restore_line_breaks(original, escaped), fixed)
        self.assertEqual(restore_line_breaks("a\nb", r"甲\r\n乙"), "甲\n乙")
        for source, result in [("a", r"a\nb"), ("a\nb\nc", r"a\nb"),
                               ("a\nb", r"a\\nb"), ("use C:\\new\nnext", r"C:\new")]:
            self.assertEqual(restore_line_breaks(source, result), result)
        self.tr._call_api = lambda prompt, text, *args: text.replace("\n", r"\n")
        protected = "run `printf '\\n'`\nnext\n\n```sh\necho hi\n```"
        self.assertEqual(self.tr.translate(protected, "ja-JP"), protected)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "mirror.jsonl"
            store = MirrorStore(path)
            store.append(dict(kind="model_final", original_text=original, translated_text=escaped, id="a"))
            store.append(dict(kind="user_inbound", original_text="请识别图片", source_lang="ja-JP", id="b"))
            before = path.read_bytes()
            reopened = MirrorStore(path)
            self.assertEqual(reopened.recent()[0]["translated_text"], fixed)
            self.assertEqual(reopened.older("b", 1)[0]["translated_text"], fixed)
            self.assertEqual(reopened.recent()[1]["source_lang"], "zh-CN")
            self.assertEqual(path.read_bytes(), before)

    def test_input_language_from_prose_not_mirror_or_image_marker(self):
        from airlock_core import input_language
        marker = "[截图:1234567890abcdef]"
        for text, lang in [("请逐一识别这三张图片。", "zh-CN"), ("請辨識這三張圖片", "zh-TW"),
                           ("画像を確認してください", "ja-JP"), ("Describe each image", "en"),
                           ("请检查 `こんにちは`", "zh-CN")]:
            self.assertEqual(input_language(marker + text, "ja-JP"), lang)
        self.main.mirror_language = "ja-JP"
        row = self.main.dispatch_inbound("请检查图片", translated_text="Check the image", mode="preview_only")
        self.assertEqual((row["source_lang"], row["target_lang"]), ("zh-CN", "en-US"))
        self.assertEqual(self.main.mirror_language, "ja-JP")

    def test_inbound_image_is_never_translated_or_submitted_by_preview(self):
        marker = self.main.images.add(PNG)["marker"]
        with mock.patch.object(self.main, "_translate", return_value="Describe") as translate, \
             mock.patch.object(self.main.dispatcher, "send_tmux", return_value={"mode":"tmux"}) as send, \
             mock.patch.object(Images, "deliver", return_value="@/tmp/shot.png") as deliver:
            text = marker + " 请描述"
            self.main.translate_inbound(text)
            translate.assert_called_once_with("请描述", "en-US", "to_sandbox")
            deliver.assert_not_called()
            send.assert_not_called()
            self.main.dispatch_inbound(text, translated_text="Describe")
            send.assert_called_once_with("@/tmp/shot.png Describe", submit=True)
            self.assertEqual(deliver.call_args.args[1], [base64.b64decode(PNG)])
            self.assertNotIn(PNG, self.main.store.log_path.read_text())
            with self.assertRaises(ValueError):
                self.main.dispatch_inbound(text, mode="headless")

    def test_malformed_expired_or_foreign_images(self):
        for data in ["bad", PNG[:-8], PNG[:45]+"z"+PNG[46:], base64.b64encode(b"text").decode()]:
            with self.assertRaises(ValueError):
                self.main.images.add(data)
        with mock.patch("prism_sessions.time.monotonic", return_value=0):
            ref = self.main.images.add(PNG)["marker"]
        with self.assertRaises(ValueError):
            Images().resolve(ref)
        with mock.patch("prism_sessions.time.monotonic", return_value=901), self.assertRaises(ValueError):
            self.main.images.resolve(ref)

    def test_clipboard_requires_local_gesture_and_consumes_grant(self):
        grant = LocalPaste()
        with mock.patch("studio_mac.subprocess.run") as run:
            run.return_value.stdout = PNG.encode()
            grant.keypress(b"ordinary text")
            self.assertEqual(grant.take(), b"")
            run.assert_not_called()
            grant.keypress(b"\x16")
            a, b = socket.socketpair()
            with a, b:
                a.sendall(b"PNG!")
                receive_copy(b, grant)
                data = base64.b64decode(PNG)
                self.assertEqual(a.recv(4+len(data)), len(data).to_bytes(4,"big")+data)
            self.assertEqual(grant.take(), b"")
            grant.keypress(b"\x16")
            with mock.patch("studio_mac.time.monotonic", return_value=time.monotonic()+10):
                self.assertEqual(grant.take(), b"")

    def test_mac_coalesced_paste_and_panel_grant_is_one_shot(self):
        grant = LocalPaste()
        with mock.patch("studio_mac.subprocess.run") as run:
            run.return_value.stdout = PNG.encode()
            grant.keypress(b"\x1b[200~\x16\x10\x1b[201~")
            run.assert_not_called()
            grant.keypress(b"\x16\x10")
            self.assertEqual(grant.take(), base64.b64decode(PNG))
            self.assertEqual(grant.take(), b"")
            run.assert_called_once()

    def test_bridge_embedded_only_and_tool_images(self):
        image = {"type":"image","source":{"type":"base64","media_type":"image/png","data":PNG}}
        part = image_part(image)
        self.assertEqual(part, {"type":"input_image","image_url":"data:image/png;base64,"+PNG})
        self.assertEqual(tool_output({"content":[image]}, str), [part])
        self.assertEqual(tool_output({"content":"ok"}, str), "ok")
        with self.assertRaises(ValueError):
            image_part({"source":{"type":"url","url":"https://example.invalid"}})

    def test_responses_delta_completed_and_truncated(self):
        delta = b'data: {"type":"response.output_text.delta","delta":"Hello"}\n'
        final = b'data: {"type":"response.completed","response":{"status":"completed"}}\n'
        seen = []
        body = self.tr._stream_body(io.BytesIO(delta+final), 2048, seen.append)
        self.assertEqual(seen, ["Hello"])
        self.assertEqual(json.loads(body)["status"], "completed")
        for suffix in [b"", b"data: [DONE]\n", b'data: {"type":"response.failed"}\n']:
            with self.assertRaises(TranslationError):
                self.tr._stream_body(io.BytesIO(delta+suffix), 2048, seen.append)

    def test_chat_and_nonstream_relay(self):
        self.tr.cfg.wire_api = "chat"
        data = b'data: {"choices":[{"delta":{"content":"ok"}}]}\ndata: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n'
        body = self.tr._stream_body(io.BytesIO(data), 2048, lambda v: None)
        self.assertEqual(json.loads(body)["choices"][0]["message"]["content"], "ok")
        self.assertEqual(self.tr._stream_body(io.BytesIO(body), 2048, lambda v: None), body)

    def test_partial_placeholder_and_failure_cleanup(self):
        sub = self.main.store.subscribe()
        def emit(prompt, text, progress):
            progress("运行 ⟦FCL_")
            progress("运行 " + text.split()[-1])
            raise TranslationError("incomplete")
        with mock.patch.object(self.tr, "_call_api", side_effect=emit), \
             mock.patch.object(self.main.dispatcher, "send_tmux", return_value={"mode":"tmux"}) as send:
            with self.assertRaises(TranslationError):
                self.main.dispatch_inbound("Run `pwd`")
            send.assert_not_called()
        self.assertEqual([sub.get_nowait()["translated_text"] for _ in range(3)], ["运行 ", "运行 `pwd`", ""])
        self.assertEqual(self.main.store.recent(), [])
        self.assertEqual(json.loads((self.root/"state.json").read_text())["partial"], {})

    def test_delivery_receipts_survive_restart_and_reject_different_text(self):
        fields = dict(original_text="draft", translated_text="reviewed")
        with mock.patch.object(self.main.dispatcher, "send_tmux", return_value={}) as send:
            result = self.main.submit_once("a"*32, **fields)
            send.assert_called_once()
        other = self.runtime()
        self.addCleanup(other.stop)
        with mock.patch.object(other.dispatcher, "send_tmux") as send:
            replay = other.submit_once("a"*32, **fields)
            self.assertEqual(replay, {"duplicate":True, "id":result["id"]})
            with self.assertRaisesRegex(ValueError,"改变"):
                other.submit_once("a"*32, original_text="different")
            send.assert_not_called()

    def test_ambiguous_delivery_never_repeats(self):
        with mock.patch.object(self.main.dispatcher, "send_tmux", side_effect=RuntimeError) as send:
            with self.assertRaises(RuntimeError):
                self.main.submit_once("b"*32, original_text="x", translated_text="y")
            with self.assertRaisesRegex(ValueError,"未知"):
                self.main.submit_once("b"*32, original_text="x", translated_text="y")
            send.assert_called_once()

    def test_serialization_and_retry_before_delivery(self):
        with self.main._delivery, self.assertRaisesRegex(ValueError,"正在投递"):
            self.main.submit_once("c"*32, original_text="first")
        with mock.patch.object(self.main,"translate_inbound",side_effect=TranslationError("offline")), self.assertRaises(TranslationError):
            self.main.submit_once("c"*32, original_text="first")
        with mock.patch.object(self.main,"translate_inbound",return_value={"translated_text":"test","passthrough":False,
                    "latency_sec":0,"target_lang":"en-US"}), mock.patch.object(self.main.dispatcher,"send_tmux",return_value={}) as send:
            self.main.submit_once("c"*32, original_text="first")
            send.assert_called_once()

    def test_history_page_crosses_rotation_without_duplicates(self):
        store = self.main.store
        store.max_bytes = 1
        for i in range(4):
            store.append({"id":str(i)})
        self.assertEqual([e["id"] for e in store.older("3",2)], ["1","2"])
        self.assertEqual(store.older("missing", 80), [])

    def test_session_activity_unread_and_pin_are_scoped(self):
        index, key = self.new_index()
        index.get(key).store.append({"ts":time.time()+1,"kind":"model_final","id":"test"})
        index.update(key, {"op":"pin","pinned":True})
        with mock.patch.object(index,"_probe",return_value={}):
            one,two = index.items()
            self.assertTrue(two["pinned"])
            self.assertEqual((one["unread"],two["unread"]), (0,1))
            index.update(key, {"op":"read"})
            self.assertEqual(index.items()[1]["unread"],0)

    def test_editor_private_recovery_and_unicode_cursor(self):
        import prism_editor as ed
        path = self.root/"draft.json"
        self.assertEqual(ed.rows_for("中文\nabc",4,4),(["中文","abc"],(1,1)))
        ed.save(path, {"input":"测试\nsecond", "preview":{"translated_text":"test"}})
        self.assertEqual(ed.load(path)["input"],"测试\nsecond")
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        ed.save(path,{})
        self.assertFalse(path.exists())

    def test_tui_failed_send_keeps_preview_and_same_receipt(self):
        import types
        import studio_terminal as st
        api=mock.Mock(side_effect=[dict(translated_text="edited",target_lang="en-US"),OSError(),{}])
        with mock.patch.dict(sys.modules,{"fclaude":types.SimpleNamespace(_airlock_api_request=api),"readline":mock.Mock()}), \
             mock.patch("builtins.input",side_effect=[":p draft",":send",":send",":q"]), \
             mock.patch("builtins.print"),mock.patch("studio_terminal.subprocess.run"):
            st.compose()
        calls=[a.args[2] for a in api.call_args_list if a.args[1]=="/api/send"]
        self.assertEqual(len(calls),2)
        self.assertEqual(calls[0],calls[1])
        self.assertEqual(calls[0]["translated_text"],"edited")

    def test_tui_current_reply_does_not_default_to_last(self):
        from studio_terminal import visible_index
        rows=[{"original_text":"First response here","translated_text":"先前"},
              {"original_text":"Most recent response","translated_text":"后来"}]
        self.assertEqual(visible_index(rows,["","● First response here",""]),0)
        self.assertEqual(visible_index(rows,["先前"]),0)
        self.assertIsNone(visible_index(rows,["unrelated output"]))

    def test_preview_preserves_first_letter_and_blocks_uncertain_delivery(self):
        import prism_editor as editor
        draft = dict(text="你好", translated_text="hello")
        with mock.patch.object(editor, "expanded", contextlib.nullcontext), \
             mock.patch.object(editor, "raw", contextlib.nullcontext), \
             mock.patch.object(editor.termios, "tcflush"), mock.patch.object(editor, "draw", return_value=0):
            for sequence, expected in [
                (["好"], (":tr", "好")),
                (["e"], (":tr", "e")),
                (["\x05"], ":edit"),
                (["\x0f"], ":tr"),
                ([("paste", "new text"), "\r", "\x13"], ":send"),
                (["\t", "t"], (":tr", "t")),
                (["\r"], ":send"),
            ]:
                with mock.patch.object(editor, "read_key", side_effect=sequence) as read:
                    self.assertEqual(editor.review(draft), expected)
                    self.assertEqual(read.call_count, len(sequence))
            with mock.patch.object(editor, "read_key", side_effect=["\r", "\033"]):
                self.assertEqual(editor.review(dict(draft, request_id="pending")), ":back")

    def test_history_search_preview_is_never_persisted(self):
        import prism_editor as editor
        saved = []
        with mock.patch.object(editor, "raw", contextlib.nullcontext), \
             mock.patch.object(editor.select, "select", return_value=([0], [], [])), \
             mock.patch.object(editor, "zoom"), contextlib.redirect_stdout(io.StringIO()):
            for seq, expected in [
                (["\x12","旧","\033","\x05","\r"], ("草稿",True)),
                (["\x12","空","\r","\r"], ("草稿",False)),
                (["\x12","旧","\r","\r"], ("旧记录",False)),
            ]:
                with mock.patch.object(editor, "key", side_effect=seq):
                    self.assertEqual(editor.edit("草稿", saved.append, lambda _:None, ["旧记录"]), expected)
            self.assertEqual(saved, ["旧记录"])

    def test_adaptive_layout_and_visual_cursor(self):
        from studio_terminal import choose_layout
        from prism_editor import visual_move
        self.assertEqual(choose_layout("auto", 80, 24), "original")
        self.assertEqual(choose_layout("auto", 104, 40), "stack")
        self.assertEqual(choose_layout("auto", 140, 30), "split")
        self.assertEqual(choose_layout("mirror", 130, 40), "mirror")
        text = "中文稿\nA\n昨天好"
        cursor, goal = visual_move(text, 2, 10, 1, None)
        self.assertEqual((cursor,goal), (5,4))
        self.assertEqual(visual_move(text, cursor, 10, 1, goal), (8,4))
        self.assertEqual(visual_move("12345678", 2, 4, 1, None), (6,2))

    def test_notifications_only_on_transitions(self):
        from terminal_mirror import alerts
        previous = [{"id":"main"},{"id":"other","reply":"old"}]
        new = [{"id":"main","reply":"first"},{"id":"other","reply":"new"}]
        self.assertEqual(list(alerts([], new, "main")), [])
        self.assertEqual(list(alerts(new, new, "main")), [])
        self.assertEqual(list(alerts(previous, new, "main")), [(new[1],"done")])
        new[1]["failed"] = True
        self.assertEqual(list(alerts(previous, new, "main")), [(new[1],"error")])
        new[0]["attention"] = True
        self.assertEqual(next(alerts(previous, new, "main")), (new[0],"approval"))

    def test_attachment_metadata_scope_and_mac_expiry(self):
        images = Images()
        m = images.add(PNG)["marker"]
        item, = images.describe(m)
        self.assertEqual((item["width"],item["height"]), (1,1))
        self.assertEqual(Images().describe(m), [{"expired":True}])
        local = LocalPaste()
        local.image = base64.b64decode(PNG)
        local.expires = time.monotonic()+5
        self.assertEqual(item["ref"], hashlib.sha256(local.take()).hexdigest())
        self.assertIn(item["ref"],local.recent)
        local.directory = self.root
        self.assertFalse(local.preview("../other.png"))
        with mock.patch("time.monotonic",return_value=time.monotonic()+901):
            local.expire()
            self.assertFalse(local.recent)
            self.assertFalse(local.preview(item["ref"]))
            self.assertTrue(images.describe(m)[0]["expired"])

    def test_live_upload_during_attachment_panel_persists_once(self):
        import prism_editor as editor
        from concurrent.futures import Future
        images = Images()
        marker = images.add(PNG)["marker"]
        uploads = editor.Uploads(None)
        self.addCleanup(uploads.close)
        pending = Future()
        uploads.pending.append(pending)
        def keys():
            pending.set_result(marker)
            yield None
            yield "\033"
        saved = []
        api = mock.Mock(return_value={"items":images.describe(marker)})
        with mock.patch.object(editor, "expanded", contextlib.nullcontext), \
             mock.patch.object(editor, "raw", contextlib.nullcontext), mock.patch.object(editor, "draw") as draw, \
             mock.patch.dict(sys.modules, fclaude=mock.Mock(_airlock_api_request=api)), \
             mock.patch.object(editor, "read_key",side_effect=keys()):
            result = editor.manage_images("a", uploads, saved.append)
        self.assertEqual(saved, ["a"+marker+" "])
        self.assertEqual(result, saved[0])
        self.assertIn("正在暂存", str(draw.call_args_list[0]))
        self.assertIn("1×1", str(draw.call_args_list[1]))
        api.assert_called_once_with("POST","/api/image-info",{"markers":marker})

    def test_block_enter_while_uploading_and_redraw_empty_editor(self):
        import prism_editor as editor
        from concurrent.futures import Future
        uploads = editor.Uploads(None)
        self.addCleanup(uploads.close)
        pending = Future()
        uploads.pending.append(pending)
        def keys():
            yield "\r"
            pending.set_exception(ValueError())
            yield "\x15"
            yield "\r"
        with mock.patch.object(editor, "raw", contextlib.nullcontext), \
             mock.patch.object(editor.select, "select", return_value=([0], [], [])), \
             mock.patch.object(editor,"key",side_effect=keys()),contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(editor._edit("old",lambda _:None,lambda _:None,[],"",False,uploads),("",False))
        frames=output.getvalue().split("\033[H\033[J")
        self.assertGreaterEqual(len(frames),4)
        self.assertNotIn("old", frames[-1])

    def test_unzoom_rechecks_layout_and_compact_status(self):
        import prism_editor as editor
        import terminal_mirror as mirror
        with mock.patch.dict(os.environ,TMUX_PANE="%7"), \
             mock.patch.object(editor.subprocess,"run",return_value=mock.Mock(returncode=0,stdout="1")), \
             mock.patch("studio_terminal.reflow") as reflow:
            editor.zoom(False)
            reflow.assert_called_once_with(None,"%7")
        fmt=mirror.status_format(("en-US⇄zh-CN · 1.5s","green"))
        self.assertIn("en⇄zh,",fmt)
        self.assertIn("#{@activity}",fmt)
        self.assertIn("en-US⇄zh-CN",fmt)
        # tmux's plain < compares strings ("158" sorts before "76").
        import studio_terminal
        run = mock.Mock()
        studio_terminal.configure_keys(run, "%1", "%2", "%3", "%4")
        shortcuts = run.call_args_list[0].args[-1]
        self.assertIn("#{e|<:#{client_width},76}", shortcuts)
        for value in (shortcuts,fmt):
            self.assertIn("#{e|<:#{client_width},104}",value)

    def test_mac_notification_test_reports_permission_no_transcript(self):
        import prism_editor as editor
        import studio_mac
        with mock.patch.object(editor,"host_reply",return_value=b"NO") as send:
            self.assertIn("系统设置",editor.notification_test())
            self.assertEqual(send.call_args.args[0],b"NOTE\x00\x0aPrism\ntest")
        with mock.patch.object(studio_mac,"notification_app",return_value="/test") as app, \
             mock.patch.object(studio_mac.subprocess,"run",return_value=mock.Mock(returncode=5)) as run:
            self.assertEqual(studio_mac.notify_mac("恶意\n文字","test"),b"ER")
            self.assertEqual(studio_mac.notify_mac("Prism","raw text"),b"ER")
            app.assert_not_called()
            self.assertEqual(studio_mac.notify_mac("Prism","test"),b"QU")
            self.assertEqual(run.call_args.kwargs["input"],b"Prism\ntest")

    def test_attachment_reorder_remove_and_preview_by_digest(self):
        import prism_editor as editor
        images = Images()
        a,b = [images.add(PNG)["marker"] for _ in range(2)]
        with mock.patch.object(editor, "expanded", contextlib.nullcontext), \
             mock.patch.object(editor, "raw", contextlib.nullcontext), mock.patch.object(editor, "draw"), \
             mock.patch.dict(sys.modules, fclaude=mock.Mock(_airlock_api_request=mock.Mock(return_value={"items":images.describe(a+b)}))), \
             mock.patch.object(editor, "host_event") as send, \
             mock.patch.object(editor, "read_key",side_effect=["\033[C","\r","d","\033"]):
            self.assertEqual(editor.manage_images("左"+a+"右"+b),"左"+b+"右")
            send.assert_called_once_with(b"SHOW"+images.describe(a)[0]["ref"].encode())


if __name__ == "__main__":
    unittest.main()
