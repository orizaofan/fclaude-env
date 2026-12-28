#!/usr/bin/env python3
"""Offline unit tests for fclaude host-side Semantic Airlock (final-output-only translation mirror)."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

from airlock_core import (  # noqa: E402
    ClaudeTranscriptWatcher,
    MirrorStore,
    OpenAICompatTranslator,
    PlaceholderShield,
    TranslatorConfig,
    TranslationError,
    is_passthrough_input,
)
from airlock_server import (  # noqa: E402
    AirlockRuntime,
    AirlockServer,
    SandboxDispatcher,
    make_handler,
)


class ShieldAndPassthroughTests(unittest.TestCase):
    def test_placeholder_shield_preserves_math_code_and_commands(self) -> None:
        shield = PlaceholderShield()
        src = (
            "Consider the elliptic curve $E/\\mathbb{Q}$ and cohomology $H^1(X, \\mathcal{O}_X)$.\n\n"
            "$$\\sum_{n=1}^{\\infty} \\frac{1}{n^s} = \\prod_p (1 - p^{-s})^{-1}$$\n\n"
            "Run `pytest -q tests/test_math.py` (cost is $100 and $200, not math):\n\n"
            "```bash\nset -euo pipefail\necho \"$HOME\" && npm run build\n```\n"
            "See https://example.org/docs?a=1."
        )
        shielded, tok_map = shield.shield(src)
        self.assertNotIn("npm run build", shielded)
        self.assertNotIn("pytest -q", shielded)
        self.assertNotIn("\\prod_p", shielded)
        self.assertNotIn("H^1(X", shielded)
        self.assertNotIn("https://example.org", shielded)
        # Currency strings should remain plain prose, not frozen as math
        self.assertIn("$100 and $200", shielded)
        self.assertGreaterEqual(len(tok_map), 6)

        # Simulate translated prose keeping tokens intact (even with slight space inside one bracket)
        first_tok = next(iter(tok_map))
        tweaked = shielded.replace(first_tok, first_tok.replace("⟦", "⟦ ").replace("⟧", " ⟧"))
        restored, missing = shield.unshield(tweaked, tok_map)
        self.assertEqual(missing, [])
        self.assertEqual(restored, src)

    def test_missing_placeholder_detected(self) -> None:
        shield = PlaceholderShield()
        shielded, tok_map = shield.shield("Run `git status` now.")
        tok = next(iter(tok_map))
        _, missing = shield.unshield(shielded.replace(tok, "git status"), tok_map)
        self.assertEqual(missing, [tok])

    def test_passthrough_commands_and_confirmations(self) -> None:
        for cmd in ("/compact", "/clear", "/model", "!ls -la", "y", "N", "yes", "1", "```bash\nls\n```", ""):
            self.assertTrue(is_passthrough_input(cmd), f"Expected passthrough for {cmd!r}")
        for prose in ("请证明这个定理", "Explain why `useEffect` reruns here", "y please explain more"):
            self.assertFalse(is_passthrough_input(prose), f"Did not expect passthrough for {prose!r}")


class TranscriptFilterTests(unittest.TestCase):
    def test_only_final_model_output_emitted_skips_bash_tools_thinking_and_sidechain(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj_dir = Path(td) / "projects" / "-workspace"
            proj_dir.mkdir(parents=True)
            jsonl = proj_dir / "sess-001.jsonl"

            records = [
                # 1. User prompt
                {"type": "user", "sessionId": "sess-001", "message": {"role": "user", "content": "Check tests and prove lemma."}},
                # 2. Thinking + Bash tool_use -> MUST SKIP
                {
                    "type": "assistant",
                    "sessionId": "sess-001",
                    "message": {
                        "id": "msg_step1",
                        "role": "assistant",
                        "stop_reason": "tool_use",
                        "content": [
                            {"type": "thinking", "thinking": "I should run pytest first."},
                            {"type": "text", "text": "Let me run the test suite first."},
                            {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "pytest -q"}},
                        ],
                    },
                },
                # 3. Bash tool_result -> MUST SKIP
                {
                    "type": "user",
                    "sessionId": "sess-001",
                    "message": {
                        "role": "user",
                        "content": [{"type": "tool_result", "tool_use_id": "toolu_1", "content": "5 passed in 0.2s"}],
                    },
                },
                # 4. Split streaming message: line 1 has text (stop_reason=None), line 2 adds Bash tool_use -> MUST CANCEL & SKIP
                {
                    "type": "assistant",
                    "sessionId": "sess-001",
                    "message": {
                        "id": "msg_step2",
                        "role": "assistant",
                        "stop_reason": None,
                        "content": [{"type": "text", "text": "Checking git status too..."}],
                    },
                },
                {
                    "type": "assistant",
                    "sessionId": "sess-001",
                    "message": {
                        "id": "msg_step2",
                        "role": "assistant",
                        "stop_reason": "tool_use",
                        "content": [{"type": "tool_use", "id": "toolu_2", "name": "Bash", "input": {"command": "git status"}}],
                    },
                },
                # 5. Subagent sidechain final output -> MUST SKIP
                {
                    "type": "assistant",
                    "sessionId": "sess-001",
                    "isSidechain": True,
                    "message": {
                        "id": "msg_side",
                        "role": "assistant",
                        "stop_reason": "end_turn",
                        "content": [{"type": "text", "text": "Subagent internal summary"}],
                    },
                },
                # 6. FINAL model output (end_turn, zero tool_use) -> MUST EMIT ONLY THIS!
                {
                    "type": "assistant",
                    "sessionId": "sess-001",
                    "message": {
                        "id": "msg_final",
                        "role": "assistant",
                        "stop_reason": "end_turn",
                        "content": [
                            {"type": "thinking", "thinking": "All checks passed, summarize proof."},
                            {"type": "text", "text": "All tests pass (`pytest -q`). By Stokes' theorem, $\\int_{\\partial M} \\omega = \\int_M d\\omega$."},
                        ],
                    },
                },
            ]
            jsonl.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            watcher = ClaudeTranscriptWatcher(
                projects_dir=Path(td) / "projects",
                settle_seconds=1.0,
                idle_flush_seconds=5.0,
            )
            t0 = 1000.0
            # First poll ingests lines; settle grace window hasn't elapsed yet
            self.assertEqual(watcher.poll(now=t0), [])
            # After settle_seconds, ONLY msg_final should emit
            ready = watcher.poll(now=t0 + 1.5)
            self.assertEqual(len(ready), 1)
            ev = ready[0]
            self.assertEqual(ev.message_id, "msg_final")
            self.assertEqual(ev.stop_reason, "end_turn")
            self.assertIn("Stokes' theorem", ev.text)
            self.assertNotIn("Let me run the test suite", ev.text)
            self.assertNotIn("Subagent", ev.text)
            self.assertGreaterEqual(ev.tool_steps_skipped, 2)

            # Subsequent poll must not duplicate
            self.assertEqual(watcher.poll(now=t0 + 10.0), [])

    def test_strict_end_turn_only_never_flushes_unfinished_or_max_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj_dir = Path(td) / "projects" / "-workspace"
            proj_dir.mkdir(parents=True)
            jsonl = proj_dir / "strict.jsonl"
            records = [
                {
                    "type": "assistant",
                    "sessionId": "s_strict",
                    "message": {
                        "id": "msg_unfinished",
                        "role": "assistant",
                        "stop_reason": None,
                        "content": [{"type": "text", "text": "Intermediate streaming thought not ended yet."}],
                    },
                },
                {
                    "type": "assistant",
                    "sessionId": "s_strict",
                    "message": {
                        "id": "msg_truncated",
                        "role": "assistant",
                        "stop_reason": "max_tokens",
                        "content": [{"type": "text", "text": "Truncated output hitting token limit."}],
                    },
                },
            ]
            jsonl.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            watcher = ClaudeTranscriptWatcher(
                projects_dir=Path(td) / "projects",
                settle_seconds=1.0,
                idle_flush_seconds=5.0,
                strict_final_only=True,
            )
            self.assertEqual(watcher.poll(now=100.0), [])
            # Even after 60 seconds (> idle_flush_seconds), neither None nor max_tokens may emit!
            self.assertEqual(watcher.poll(now=160.0), [])

            # Once a real end_turn arrives, ONLY that end_turn emits
            with open(jsonl, "a", encoding="utf-8") as f:
                f.write(
                    json.dumps({
                        "type": "assistant",
                        "sessionId": "s_strict",
                        "message": {
                            "id": "msg_done",
                            "role": "assistant",
                            "stop_reason": "end_turn",
                            "content": [{"type": "text", "text": "Confirmed final answer."}],
                        },
                    }) + "\n"
                )
            self.assertEqual(watcher.poll(now=161.0), [])
            ready = watcher.poll(now=162.5)
            self.assertEqual([r.message_id for r in ready], ["msg_done"])

    def test_ensure_tmux_never_types_into_an_existing_pane(self) -> None:
        from unittest import mock

        disp = SandboxDispatcher(container="fclaude-sandbox", tmux_session="claude")
        calls: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            class _R:
                returncode = 0
                stdout = ""
                stderr = ""
            r = _R()
            if "inspect" in cmd:
                r.stdout = "running|false|runsc-stealth\n"
            elif "display-message" in cmd:
                self.assertIn("=claude:", cmd)
                r.stdout = "%7|1|0|0|bash|55\n"
            elif "foreground" in cmd:
                r.stdout = "55|" + fake_run.pane_cmd
            return r

        # A shell can contain an unsent draft, even when no child is running.
        for shell in ("bash", "sh", "dash", "zsh", "ash"):
            fake_run.pane_cmd = shell
            with self.subTest(shell=shell), mock.patch("airlock_server.subprocess.run", side_effect=fake_run):
                res = disp.ensure_tmux(launch_claude=True)
                self.assertFalse(res["created"])
                self.assertFalse(res["launched_claude"])
                self.assertTrue(res["manual_launch_required"])
                self.assertFalse(any("send-keys" in c or "paste-buffer" in c for c in calls))

        # Case 2: existing tmux already running claude -> MUST NOT double-launch
        calls.clear()
        fake_run.pane_cmd = "claude"
        with mock.patch("airlock_server.subprocess.run", side_effect=fake_run):
            res2 = disp.ensure_tmux(launch_claude=True)
        self.assertFalse(res2["launched_claude"])
        self.assertTrue(res2.get("already_running_claude"))
        self.assertFalse(any("send-keys" in c for c in calls))

        # Case 3: existing tmux running busy foreground editor (vim) -> MUST NOT send claude
        calls.clear()
        fake_run.pane_cmd = "vim"
        with mock.patch("airlock_server.subprocess.run", side_effect=fake_run):
            res3 = disp.ensure_tmux(launch_claude=True)
        self.assertFalse(res3["launched_claude"])
        self.assertEqual(res3.get("busy_command"), "vim")
        self.assertFalse(any("send-keys" in c for c in calls))

    def test_unknown_or_busy_pane_must_not_receive_input(self):
        import subprocess
        from unittest import mock

        disp = SandboxDispatcher()
        for rc, output in [(1, ""), (1, "%7|1|0|0|bash|55"), (0, ""), (0, "%7|1|0|0|"),
                           (0, "%7|1|0|1|bash|55"), (0, "%7|0|0|0|bash|55"),
                           (0, "%7|1|0|0|bash\n%8|1|0|0|vim")]:
            with self.subTest(rc=rc, output=output), mock.patch.object(
                disp, "container_running", return_value=True
            ), mock.patch.object(disp, "tmux_attached", return_value=True), mock.patch(
                "airlock_server.subprocess.run", return_value=subprocess.CompletedProcess([], rc, output)
            ) as run:
                with self.assertRaises(RuntimeError):
                    disp.ensure_tmux(True)
                with self.assertRaises(RuntimeError):
                    disp.send_tmux("never deliver")
                self.assertTrue(all("display-message" in c.args[0] for c in run.call_args_list))
        for name in ("node", "bun", "nodejs", "vim"):
            with self.subTest(name=name), mock.patch.object(
                disp, "container_running", return_value=True
            ), mock.patch.object(disp, "tmux_attached", return_value=True), mock.patch(
                "airlock_server.subprocess.run",
                side_effect=lambda cmd, **kw: subprocess.CompletedProcess(
                    cmd, 0, "%7|1|0|0|bash|55" if "display-message" in cmd else "61|" + name
                ),
            ) as run:
                response = disp.ensure_tmux(True)
                self.assertEqual(response["busy_command"], name)
                self.assertFalse(response.get("already_running_claude"))
                with self.assertRaises(RuntimeError):
                    disp.send_tmux("never deliver")
                self.assertTrue(all("display-message" in c.args[0] or "foreground" in c.args[0]
                                    for c in run.call_args_list))

    def test_pane_changed_after_paste(self):
        import subprocess
        from unittest import mock

        disp = SandboxDispatcher()
        with mock.patch.object(disp, "tmux_attached", return_value=True), mock.patch.object(
            disp, "_active_pane", side_effect=[("%7", "claude", "51"), ("%7", "claude", "52")]
        ), mock.patch("airlock_server.subprocess.run", return_value=subprocess.CompletedProcess([], 0)) as run:
            with self.assertRaisesRegex(RuntimeError, "Enter"):
                disp.send_tmux("test")
            self.assertFalse(any("send-keys" in c.args[0] for c in run.call_args_list))

    def test_airlock_server_startup_stdout_never_contains_token(self) -> None:
        import os
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            tok_file = td_p / "airlock" / "token"
            mir_file = td_p / "airlock" / "mirror.jsonl"
            proj_dir = td_p / "projects"
            proj_dir.mkdir()
            proc = subprocess.Popen(
                [
                    sys.executable,
                    str(ROOT / "scripts/airlock_server.py"),
                    "--projects-dir", str(proj_dir),
                    "--mirror-log", str(mir_file),
                    "--token-file", str(tok_file),
                    "--bind-host", "127.0.0.1",
                    "--bind-port", "0",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                for _ in range(40):
                    if tok_file.is_file() and tok_file.read_text().strip():
                        break
                    time.sleep(0.1)
                token = tok_file.read_text().strip()
                self.assertGreater(len(token), 16)
                self.assertEqual(tok_file.stat().st_mode & 0o777, 0o600)
                self.assertEqual(tok_file.parent.stat().st_mode & 0o777, 0o700)
                line = proc.stdout.readline() if proc.stdout else ""
                self.assertNotIn(token, line)
                self.assertIn("Listening on http://127.0.0.1:", line)
            finally:
                proc.terminate()
                proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()

    def test_start_from_end_skips_historical_sessions_but_captures_new_turns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj_dir = Path(td) / "projects" / "-workspace"
            proj_dir.mkdir(parents=True)
            old_jsonl = proj_dir / "old.jsonl"
            old_jsonl.write_text(
                json.dumps({
                    "type": "assistant",
                    "sessionId": "old",
                    "message": {
                        "id": "old_msg",
                        "role": "assistant",
                        "stop_reason": "end_turn",
                        "content": [{"type": "text", "text": "Ancient session reply"}],
                    },
                }) + "\n",
                encoding="utf-8",
            )
            watcher = ClaudeTranscriptWatcher(
                projects_dir=Path(td) / "projects",
                settle_seconds=0.5,
                start_from_end=True,
            )
            self.assertEqual(watcher.poll(now=100.0), [])
            self.assertEqual(watcher.poll(now=105.0), [])

            # Appending a new turn to existing file MUST be captured
            with open(old_jsonl, "a", encoding="utf-8") as f:
                f.write(
                    json.dumps({
                        "type": "assistant",
                        "sessionId": "old",
                        "message": {
                            "id": "new_msg",
                            "role": "assistant",
                            "stop_reason": "end_turn",
                            "content": [{"type": "text", "text": "Fresh reply after startup."}],
                        },
                    }) + "\n"
                )
            self.assertEqual(watcher.poll(now=106.0), [])
            ready = watcher.poll(now=107.0)
            self.assertEqual(len(ready), 1)
            self.assertEqual(ready[0].message_id, "new_msg")


class StudioRegressionTests(unittest.TestCase):
    def test_auto_launch_only_when_creating_a_session(self):
        from unittest import mock
        disp = SandboxDispatcher()
        with mock.patch.object(disp, "container_running", return_value=True), mock.patch.object(
            disp, "tmux_attached", return_value=False
        ), mock.patch("airlock_server.subprocess.run") as run:
            run.return_value.returncode = 0
            result = disp.ensure_tmux(launch_claude=True)
            self.assertTrue(result["created"] and result["launched_claude"])
            run.assert_called_once()
            self.assertIn("new-session", run.call_args.args[0])
            self.assertIn("claude", run.call_args.args[0][-1])

    def test_slow_snapshot_cannot_overwrite_newer_ready_status(self):
        import os
        from unittest import mock
        from terminal_mirror import format_status_badge

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            rt = AirlockRuntime("test", root, root / "mirror.jsonl", mock.Mock(), mock.Mock())
            rt._translations["test"] = time.time()
            captured, resume, started, done = (threading.Event() for _ in range(4))
            replace = os.replace

            def slow_replace(src, dst):
                if threading.current_thread() is old:
                    captured.set()
                    resume.wait(3)
                replace(src, dst)

            def finish():
                with rt._lock:
                    rt._translations.clear()
                    rt._last_latency = 1.5
                started.set()
                rt._write_state_snapshot()
                done.set()

            old = threading.Thread(target=rt._write_state_snapshot)
            new = threading.Thread(target=finish)
            with mock.patch("airlock_server.os.replace", side_effect=slow_replace):
                old.start()
                try:
                    self.assertTrue(captured.wait(1))
                    new.start()
                    self.assertTrue(started.wait(1))
                    self.assertFalse(done.wait(0.1))
                finally:
                    resume.set()
                    old.join(3)
                    if new.ident is not None:
                        new.join(3)
            self.assertTrue(done.is_set())
            self.assertFalse(json.loads(rt._state_path.read_text())["translating_now"])
            self.assertIn("就绪 (1.5s)", format_status_badge(rt._state_path)[0])
            self.assertEqual(rt._state_path.stat().st_mode & 0o777, 0o600)

    def test_full_width_frame_preserves_last_cell_and_shorter_frame_clears_tail(self):
        from terminal_mirror import build_frame_diff
        for text, expected in (("abcd", "abcd"), ("abcdef", "abcd"), ("ab中文", "ab中"),
                               ("中文", "中文"), ("abc中", "abc")):
            for color in ("", "32"):
                frame = build_frame_diff([(text, color)], [], 4).decode()
                with self.subTest(text=text, color=color):
                    self.assertIn(expected, frame)
                    if text == "abc中":  # a wide glyph cannot fit in one remaining cell
                        self.assertIn("\033[K", frame)
                    else:
                        self.assertNotIn("\033[K", frame)
        for text in ("", "x", "中"):
            self.assertIn(b"\033[K", build_frame_diff([(text, "")], [("abcd", "")], 4))

    def test_new_session_is_visible_immediately_even_after_delayed_negative_probe(self):
        import subprocess
        from unittest import mock
        disp = SandboxDispatcher()
        started, release = threading.Event(), threading.Event()
        created = False

        def run(cmd, **kwargs):
            nonlocal created
            if "new-session" in cmd:
                created = True
                return subprocess.CompletedProcess(cmd, 0, "", "")
            self.assertIn("has-session", cmd)
            exists = created
            if threading.current_thread() is probe:
                started.set()
                release.wait(2)
            return subprocess.CompletedProcess(cmd, 0 if exists else 1, "", "")

        probe = threading.Thread(target=disp.tmux_attached)
        with mock.patch("airlock_server.subprocess.run", side_effect=run), mock.patch.object(
            disp, "container_running", return_value=True
        ), mock.patch("airlock_server.time.monotonic", return_value=42.0):
            probe.start()
            try:
                self.assertTrue(started.wait(1))
                self.assertTrue(disp.ensure_tmux()["created"])
                self.assertTrue(disp.tmux_attached())
            finally:
                release.set()
                probe.join(3)
            self.assertFalse(probe.is_alive())
            self.assertTrue(disp.tmux_attached())

    def test_failed_tmux_create_does_not_report_attached(self):
        import subprocess
        from unittest import mock
        disp = SandboxDispatcher()
        with mock.patch.object(disp, "container_running", return_value=True), mock.patch(
            "airlock_server.subprocess.run", return_value=subprocess.CompletedProcess([], 1, "", "failed")
        ):
            with self.assertRaises(RuntimeError):
                disp.ensure_tmux()
            self.assertFalse(disp.tmux_attached())


class AirlockProcessTests(unittest.TestCase):
    def setUp(self):
        from unittest import mock
        # The process helpers do not load profiles; the Mac test host may lack PyYAML.
        with mock.patch.dict(sys.modules, {"yaml": mock.Mock()}):
            import fclaude
        self.cli = fclaude
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        state = mock.patch.object(fclaude, "STATE_DIR", Path(td.name))
        state.start()
        self.addCleanup(state.stop)
        base, self.pid, self.token, self.log = fclaude._airlock_paths()
        base.mkdir()

    def test_invalid_pid_cannot_signal_a_process_group(self):
        from unittest import mock
        with mock.patch("os.kill") as raw, mock.patch("time.sleep"), mock.patch(
            "os.pidfd_open", create=True
        ) as open_pid:
            for value in ("0", "1", "-1", "invalid", "9999999999999999999999"):
                self.pid.write_text(value)
                self.assertFalse(self.cli._airlock_alive())
                with self.assertRaises(RuntimeError):
                    self.cli._stop_airlock()
            raw.assert_not_called()
            open_pid.assert_not_called()

    def test_unrelated_live_pid_is_not_airlock(self):
        import os
        from unittest import mock
        self.pid.write_text(str(os.getpid()))
        with mock.patch("os.kill") as raw, mock.patch("time.sleep"), mock.patch(
            "signal.pidfd_send_signal", create=True
        ) as send:
            self.assertFalse(self.cli._airlock_alive())
            with self.assertRaises(RuntimeError):
                self.cli._stop_airlock()
            raw.assert_not_called()
            send.assert_not_called()
        self.assertTrue(self.pid.exists())

    def test_rechecks_identity_before_escalation(self):
        import signal
        from unittest import mock
        self.pid.write_text("123")
        with mock.patch("os.pidfd_open", return_value=42, create=True), mock.patch(
            "signal.pidfd_send_signal", create=True
        ) as send, mock.patch("select.poll") as poll, mock.patch("os.close") as close, mock.patch.object(
            self.cli, "_matches_airlock", side_effect=[True, False]
        ):
            poll.return_value.poll.return_value = []
            with self.assertRaisesRegex(RuntimeError, "identity mismatch"):
                self.cli._stop_airlock()
            send.assert_called_once_with(42, signal.SIGTERM)
            close.assert_called_once_with(42)
        self.assertTrue(self.pid.exists())

    def test_forced_stop_waits_for_exit_on_same_handle(self):
        import signal
        from unittest import mock
        self.pid.write_text("123")
        with mock.patch("os.pidfd_open", return_value=42, create=True) as pin, mock.patch(
            "signal.pidfd_send_signal", create=True
        ) as send, mock.patch("select.poll") as poll, mock.patch("os.close"), mock.patch.object(
            self.cli, "_matches_airlock", return_value=True
        ):
            poll.return_value.poll.side_effect = [[], [], [], [(42, 1)]]
            self.cli._stop_airlock()
            pin.assert_called_once_with(123)
            self.assertEqual(send.call_args_list, [mock.call(42, signal.SIGTERM), mock.call(42, signal.SIGKILL)])
        self.assertFalse(self.pid.exists())

    def test_absent_process_removes_only_stale_pid(self):
        from unittest import mock
        self.pid.write_text("123")
        self.token.write_text("test")
        with mock.patch("os.pidfd_open", side_effect=ProcessLookupError, create=True), mock.patch(
            "signal.pidfd_send_signal", create=True
        ) as send:
            self.cli._stop_airlock()
            send.assert_not_called()
        self.assertFalse(self.pid.exists())
        self.assertEqual(self.token.read_text(), "test")


class StudioTerminalTests(unittest.TestCase):
    def test_mac_receiver_acks_only_complete_successful_copies(self):
        import socket
        from unittest import mock
        import studio_mac

        text = "多行\noriginal 🍎".encode("utf-8")
        frame = len(text).to_bytes(4, "big") + text
        for payload, code, ack in [(frame, 0, b"OK"), (frame, 1, b""), (frame[:-1], 0, b""),
                                   (b"\x00", 0, b""), (b"\xff" * 4, 0, b"")]:
            with self.subTest(size=len(payload), code=code), mock.patch("studio_mac.subprocess.run") as run:
                run.return_value.returncode = code
                sender, receiver = socket.socketpair()
                with sender, receiver:
                    sender.sendall(payload)
                    sender.shutdown(socket.SHUT_WR)
                    studio_mac.receive_copy(receiver)
                    receiver.shutdown(socket.SHUT_WR)
                    self.assertEqual(sender.recv(2), ack)
                if payload == frame:
                    self.assertEqual(run.call_args.args[0], ["/usr/bin/pbcopy"])
                    self.assertEqual(run.call_args.kwargs["input"], text)
                else:
                    run.assert_not_called()

    def test_mac_copy_ack_and_fallback_do_not_emit_osc52(self):
        from unittest import mock
        import studio_terminal as st

        record = dict(status="ok", original_text="original", translated_text="译文")
        with tempfile.TemporaryDirectory() as td, mock.patch.object(
            st, "LAST_REPLY_MD", Path(td) / "reply.md"
        ), mock.patch.object(st, "read_latest_replies", return_value=[record]), mock.patch.dict(
            st.os.environ, {"TMUX": "fixture", "FCLAUDE_CLIP_SOCKET": "fixture"}
        ), mock.patch.object(st, "_copy_to_mac") as copy, mock.patch("studio_terminal.subprocess.run") as run:
            run.return_value.returncode = 0
            copy.return_value = True
            self.assertIn("已复制到 Mac", st.copy_reply(False))
            copy.assert_called_once_with("译文".encode())
            self.assertNotIn("-w", run.call_args.args[0])
            copy.return_value = False
            self.assertIn("未确认", st.copy_reply(True))
            self.assertEqual(st.LAST_REPLY_MD.read_text(), "original\n")

    def test_mac_bridge_propagates_disconnect_and_renews_forward(self):
        from unittest import mock
        import studio_mac

        with mock.patch("studio_mac.subprocess.Popen") as ssh:
            proc = ssh.return_value.__enter__.return_value
            args = ["ssh", "-tt", "fixture", "start-studio"]
            paths = set()
            for result in (255, 0):
                proc.poll.return_value = proc.returncode = result
                self.assertEqual(studio_mac.launch(args), result)
                argv = ssh.call_args.args[0]
                self.assertEqual(argv[:4], ["ssh", "-S", "none", "-R"])
                remote, local = argv[4].split(":")
                self.assertFalse(Path(local).exists())
                self.assertEqual(argv[5:7], ["-tt", "fixture"])
                self.assertEqual(argv[-1], f"export FCLAUDE_CLIP_SOCKET={remote} && start-studio")
                paths.add(remote)
            self.assertEqual(len(paths), 2)

    def test_launcher_reconnects_only_for_ssh_failure(self):
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            launcher = Path(td) / "Studio.command"
            source = (ROOT / "棱镜终端.command").read_text()
            # Replace transport and timers, keeping the launcher's own retry loop.
            launcher.write_text(source.replace("/usr/bin/ssh", "test_ssh").replace("set -eu", """set -eu
sleep() { :; }
test_ssh() {
    echo attempt
    if [ "$attempt" -lt "$FAILURES" ]; then return 255; fi
    return "$RESULT"
}"""))
            for failures, result, count, expected in [(0, 0, 1, 0), (0, 1, 1, 1), (2, 0, 3, 0), (9, 0, 4, 255)]:
                proc = subprocess.run(["sh", str(launcher)], text=True, capture_output=True, timeout=3,
                                      env={"FCLAUDE_SSH_HOST": "fixture", "FAILURES": str(failures),
                                           "RESULT": str(result)})
                self.assertEqual(proc.returncode, expected)
                self.assertEqual(proc.stdout.splitlines(), ["attempt"] * count)

    def test_paste_edit_and_undo_require_confirmation(self):
        import types
        from unittest import mock
        import studio_terminal as st

        keys = [":send\nsecond", ":edit", "edited\nline", ":send", ":send",
                ":m", "first", "wrong", ":undo", "last", ":end", ":lang ja-JP", ":send", ":q"]
        def translate(method, path, payload):
            if path == "/api/config":
                return dict(sandbox_language="ja-JP", mirror_language="zh-CN")
            return dict(translated_text="translated " + payload["text"], target_lang="en-US")
        api = mock.Mock(side_effect=translate)
        with mock.patch.dict(sys.modules, {"readline": mock.Mock(),
                             "fclaude": types.SimpleNamespace(_airlock_api_request=api)}), mock.patch(
            "builtins.input", side_effect=keys
        ), mock.patch("builtins.print"), mock.patch("studio_terminal.subprocess.run"):
            st.compose()
        calls = api.call_args_list
        self.assertEqual([c.args[1] for c in calls], [
            "/api/translate", "/api/translate", "/api/send", "/api/translate", "/api/config"])
        self.assertEqual(calls[0].args[2]["text"], ":send\nsecond")
        self.assertEqual(calls[2].args[2]["translated_text"], "translated edited\nline")
        self.assertEqual(calls[3].args[2]["text"], "first\nlast")

    def test_copy_uses_stdin_and_keeps_original_and_translation_separate(self):
        from unittest import mock
        import studio_terminal as st

        record = dict(status="ok", original_text="original text", translated_text="翻译内容")
        with tempfile.TemporaryDirectory() as td, mock.patch.object(
            st, "LAST_REPLY_MD", Path(td) / "reply.md"
        ), mock.patch.object(st, "read_latest_replies", return_value=[record]), mock.patch.dict(
            st.os.environ, {"TMUX": "test"}
        ), mock.patch("studio_terminal.subprocess.run") as run:
            run.return_value.returncode = 0
            for original, expected in [(True, "original text"), (False, "翻译内容")]:
                st.copy_reply(original)
                self.assertEqual(run.call_args.kwargs["input"], expected.encode())
                self.assertNotIn(expected, str(run.call_args.args))
                self.assertEqual(st.LAST_REPLY_MD.read_text(), expected + "\n")
            record["status"] = "error"
            st.copy_reply(False)
            self.assertEqual(run.call_count, 2)

    def test_history_persisted_before_detach_even_in_multiline_input(self):
        from unittest import mock
        import studio_terminal as st

        with tempfile.TemporaryDirectory() as td:
            history = Path(td) / "composer_history"
            keys = iter([":cancel", ":m", "test line"])
            completed = []
            readline = mock.Mock()
            readline.write_history_file.side_effect = lambda p: Path(p).write_text("\n".join(completed))

            def read(prompt):
                if completed:
                    self.assertTrue(history.is_file(), "completed input was not saved before the next prompt")
                    self.assertEqual(history.read_text().splitlines(), completed)
                    self.assertEqual(history.stat().st_mode & 0o777, 0o600)
                line = next(keys, None)
                if line is None:
                    raise EOFError
                completed.append(line)
                return line

            with mock.patch.dict(sys.modules, {"readline": readline, "fclaude": mock.Mock()}), mock.patch.object(
                st, "COMPOSER_HISTORY", history
            ), mock.patch("sys.stdin.isatty", return_value=True), mock.patch(
                "builtins.input", side_effect=read
            ), mock.patch("builtins.print"), mock.patch("studio_terminal.subprocess.run"):
                st.compose()
            self.assertEqual(readline.write_history_file.call_count, 3)

    def test_bilingual_turns_and_terminal_controls(self):
        from studio_terminal import format_turn
        prompt = format_turn(dict(kind="user_inbound", original_text="运行测试", translated_text="Run tests"))
        reply = format_turn(dict(kind="model_final", original_text="All tests passed.",
                                 translated_text="全部通过。\x1b]52;c;AAAA\x07"))
        for value in ("运行测试", "已发送", "Run tests"):
            self.assertIn(value, prompt)
        for value in ("All tests passed.", "译文", "全部通过。"):
            self.assertIn(value, reply)
        self.assertNotIn("\x1b]", reply)
        self.assertNotIn("\x07", reply)
        self.assertIn("保留原文", format_turn(dict(kind="model_final", original_text="hello", status="error")))

    def test_preview_confirm_only_submits_once(self):
        import types
        from unittest import mock
        from studio_terminal import compose
        api = mock.Mock(return_value=dict(translated_text="Run tests", target_lang="en-US"))
        with mock.patch.dict(sys.modules, {"fclaude": types.SimpleNamespace(_airlock_api_request=api),
                                           "readline": mock.Mock()}), mock.patch(
            "builtins.input", side_effect=[":p 运行测试", ":send", ":send", ":q"]
        ), mock.patch("builtins.print"), mock.patch("studio_terminal.subprocess.run"):
            compose()
        self.assertEqual([c.args[1] for c in api.call_args_list], ["/api/translate", "/api/send"])
        self.assertEqual(api.call_args.args[2]["translated_text"], "Run tests")
        self.assertEqual(api.call_args.args[2]["text"], "运行测试")


    def test_multiline_cancel_does_not_resend_an_older_preview(self):
        import types
        from unittest import mock
        from studio_terminal import compose
        api = mock.Mock(return_value=dict(translated_text="Preview", target_lang="en-US"))
        keys = [":p previous", ":m", "discard", ":cancel", ":send",
                ":m", "第一行", "", "  第二行", ":end", ":send", ":q"]
        with mock.patch.dict(sys.modules, {"fclaude": types.SimpleNamespace(_airlock_api_request=api),
                                           "readline": mock.Mock()}), mock.patch(
            "builtins.input", side_effect=keys
        ), mock.patch("builtins.print"), mock.patch("studio_terminal.subprocess.run"):
            compose()
        self.assertEqual([c.args[1] for c in api.call_args_list],
                         ["/api/translate", "/api/translate", "/api/send"])
        self.assertEqual(api.call_args.args[2]["text"], "第一行\n\n  第二行")

    def test_reader_view_osc52_and_composer_utility_commands(self):
        import types
        from unittest import mock
        import studio_terminal as st

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            mir = td_p / "mirror.jsonl"
            last_md = td_p / "last_reply.md"
            rec = {
                "id": "e1",
                "kind": "model_final",
                "message_id": "m1",
                "target_lang": "zh-CN",
                "status": "ok",
                "tool_steps_skipped": 2,
                "latency_sec": 3.5,
                "original_text": "Proof complete.",
                "translated_text": "# 定理证明\n\n完整结论\x1b]52;c;EVIL\x07，没有任何截断。",
            }
            mir.write_text(json.dumps(rec, ensure_ascii=False) + "\n", encoding="utf-8")

            # Reader view preserves full untruncated text and strips untrusted OSC escapes
            rendered = st.render_reader_view(st.read_latest_replies(mir, limit=5), width=80)
            self.assertIn("定理证明", rendered)
            self.assertIn("没有任何截断", rendered)
            self.assertNotIn("\x1b]52;", rendered)

            # Explicit user OSC 52 sequence works for both direct and tmux passthrough
            self.assertTrue(st.osc52_sequence("hello", in_tmux=False).startswith("\033]52;c;"))
            self.assertTrue(st.osc52_sequence("hello", in_tmux=True).startswith("\033Ptmux;"))

            # Composer commands: :lang, :re, :copy, :status
            def fake_api(method, path, payload=None):
                if path == "/api/config":
                    return {"sandbox_language": payload["sandbox_language"], "mirror_language": payload["mirror_language"]}
                if path == "/api/retranslate":
                    return {"target_lang": "zh-TW", "latency_sec": 2.1}
                if path == "/api/status":
                    return {"sandbox_paused": False, "translator_model": "m", "sandbox_language": "en-US",
                            "mirror_language": "zh-TW", "tool_steps_skipped_total": 2, "queue_depth": 0}
                return {}

            api = mock.Mock(side_effect=fake_api)
            with mock.patch.dict(sys.modules, {"fclaude": types.SimpleNamespace(_airlock_api_request=api),
                                               "readline": mock.Mock()}), \
                 mock.patch.object(st, "MIRROR_LOG", mir), \
                 mock.patch.object(st, "LAST_REPLY_MD", last_md), \
                 mock.patch("builtins.input", side_effect=[":lang en-US zh-TW", ":re", ":copy", ":status", ":q"]), \
                 mock.patch("builtins.print"), \
                 mock.patch("studio_terminal.subprocess.run"):
                st.compose()

            self.assertEqual([c.args[1] for c in api.call_args_list],
                             ["/api/config", "/api/retranslate", "/api/status"])
            self.assertEqual(api.call_args_list[0].args[2],
                             {"sandbox_language": "en-US", "mirror_language": "zh-TW"})
            self.assertTrue(last_md.is_file())
            self.assertEqual(last_md.stat().st_mode & 0o777, 0o600)
            self.assertIn("没有任何截断", last_md.read_text(encoding="utf-8"))

    def test_format_status_badge_tracks_translating_error_and_ready(self):
        from terminal_mirror import format_status_badge

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "state.json"
            self.assertEqual(format_status_badge(sp), ("", ""))

            sp.write_text(json.dumps({
                "translating_now": True, "translating_since": 100.0, "queue_depth": 2,
                "sandbox_language": "en-US", "mirror_language": "zh-CN",
            }))
            txt, color = format_status_badge(sp, now=107.4)
            self.assertIn("翻译中 7s +2", txt)
            self.assertEqual(color, "colour214")

            sp.write_text(json.dumps({
                "translating_now": False, "last_error": "timeout",
                "sandbox_language": "en-US", "mirror_language": "zh-CN",
            }))
            txt2, color2 = format_status_badge(sp, now=110.0)
            self.assertIn("翻译失败", txt2)
            self.assertEqual(color2, "colour203")

            sp.write_text(json.dumps({
                "translating_now": False, "last_error": "", "last_latency_sec": 3.4,
                "sandbox_language": "en-US", "mirror_language": "zh-TW",
            }))
            txt3, color3 = format_status_badge(sp, now=120.0)
            self.assertIn("en-US⇄zh-TW", txt3)
            self.assertIn("3.4s", txt3)
            self.assertEqual(color3, "colour114")


class TerminalMirrorTests(unittest.TestCase):
    def test_long_reply_expands_only_into_blank_rows(self):
        from terminal_mirror import render, cells
        source = ["● Hello", "", "● Bash(ls)", "  ⎿  output", "     ⏵ auto mode on",
                  "     ● Hello", "❯ next"]
        table = {("assistant", "Hello"): "这是比较长的回复"}
        rows = [s for s, _ in render(source, table, 12)]
        self.assertEqual(rows[:2], ["● 这是比较长", "  的回复"])
        self.assertEqual(rows[2:], source[2:])
        table[("assistant", "Hello")] *= 8
        rows = [s for s, _ in render(source, table, 12)]
        self.assertTrue(rows[1].endswith("… F8"))
        self.assertLessEqual(cells(rows[1]), 12)
        self.assertEqual(rows[2:], source[2:])

    def test_scroll_routing_does_not_type_into_native_pane(self):
        from terminal_mirror import scroll, scroll_actions
        from unittest import mock
        self.assertEqual(scroll_actions(bytes([16, 16, 14])), [("scroll-up", 8), ("scroll-down", 4)])
        self.assertEqual(scroll_actions(bytes([16, 21, 12])), [("cancel", 1)])
        with mock.patch("terminal_mirror.subprocess.run") as run:
            run.return_value.returncode = 0
            scroll("example", b"plain text")
            run.assert_not_called()
            for code, command in [(16, "scroll-up"), (14, "scroll-down"), (21, "page-up"),
                                  (4, "page-down"), (20, "history-top"), (12, "cancel")]:
                scroll("example", bytes([code]))
                args = run.call_args.args[0]
                self.assertIn("=example:", args)
                self.assertEqual(args[args.index("send-keys")+1], "-X")
                self.assertEqual(args[-1], command)
                self.assertEqual("copy-mode" in args, code in (16, 21, 20))

    def test_same_rows_and_tool_output_preserved(self):
        from terminal_mirror import pairs, render
        table = pairs([
            dict(kind="user_inbound", original_text="开始测试", translated_text="Start testing.",
                 dispatch={"mode": "tmux"}),
            dict(kind="model_final", original_text="The tests passed.", translated_text="测试通过。", status="ok"),
            dict(kind="model_final", original_text="Bash(ls)", translated_text="不能替换", status="ok"),
        ])
        lines = ["❯ Start", "  testing.", "● Bash(ls)", "  ⎿  Error: Permission denied",
                 "     /tmp/file.py", "● The tests", "  passed.", "❯ ", "  ⏵⏵ auto mode on"]
        rows = [value for value, _ in render(lines, table, 40)]
        self.assertEqual(len(rows), len(lines))
        self.assertEqual(rows[:2], ["❯ 开始测试", ""])
        self.assertEqual(rows[2:5], lines[2:5])
        self.assertEqual(rows[5:7], ["● 测试通过。", ""])
        self.assertIn("自动模式已开启", rows[8])

    def test_article_heading_blank_lines_wrap_and_tool_boundaries(self):
        from terminal_mirror import pairs, render
        table = pairs([
            dict(kind="model_final", status="ok", original_text="A report", translated_text="旧回复"),
            dict(kind="model_final", status="ok",
                 original_text="# A report\n\nFirst **paragraph**.\n\nSecond paragraph.",
                 translated_text="# 报告\n\n第一段。\n\n第二段。"),
        ])
        lines = ["● A report", "", "  First", "  paragraph.", "  ", "  Second paragraph.",
                 "", "● Bash(ls)", "  ⎿  Second paragraph.", "❯ "]
        expected = ["● 报告", "", "  第一段。", "", "", "  第二段。"]
        result = [s for s, _ in render(lines, table, 122)]
        self.assertEqual(result[:6], expected)
        self.assertEqual(result[6:], lines[6:])

    def test_mirror_matches_visible_links_and_detached_japanese_paragraphs(self):
        from terminal_mirror import pairs, render, visible_text
        label = "BBC Science & Environment"
        link = f"[{label}](https://example.org/news_(asia))"
        r = dict(kind="model_final", status="ok",
                 original_text=f"Article\n\n**Additional sources consulted:** {link}.",
                 translated_text=f"記事\n\n**参照した追加の情報源：** {link}。")
        lines = ["  Additional sources consulted: BBC Science &", "  Environment.", "", "❯ hello"]
        rows = [s for s, _ in render(lines, pairs([r]), 72)]
        self.assertEqual(rows, ["  参照した追加の情報源： BBC Science & Environment。", "", "", "❯ hello"])
        conflict = dict(r, original_text=r["original_text"].replace("org", "net"), translated_text="記事\n\n別の訳")
        self.assertEqual([s for s, _ in render(lines, pairs([r, conflict]), 72)], lines)
        tool = ["● Bash(cmd)", "  ⎿  output", ""] + lines
        self.assertEqual([s for s, _ in render(tool, pairs([r]), 72)], tool)
        self.assertEqual(visible_text("*これらの記事* a*b*c a**b**c `**abc**`"), "これらの記事 a*b*c a**b**c **abc**")

    def test_emphasized_sources_in_json_wrapped_translation(self):
        from terminal_mirror import pairs, render, visible_text
        from studio_terminal import readable_translation
        title = "A long article about recent events in Asia"
        link = "[CNA](https://news.example/report)"
        source = f"**{title}**\n\n*See {link} for details.*"
        translated = f"**亚洲新闻**\n\n*详见 {link}。*"
        record = dict(kind="model_final", status="ok", original_text=source,
                      translated_text=json.dumps(translated))
        self.assertEqual(readable_translation(record), translated)
        self.assertEqual(visible_text(translated), "亚洲新闻\n\n详见 CNA。")
        lines = ["● " + title, "", "  See CNA for details."]
        self.assertEqual([s for s, _ in render(lines, pairs([record]), 80)],
                         ["● 亚洲新闻", "", "  详见 CNA。"])
        invalid = dict(record, translated_text='"bad\\n\\n\\u001b"')
        self.assertEqual(readable_translation(invalid), invalid["translated_text"])

    def test_cropped_article_needs_unique_adjacent_paragraph(self):
        from terminal_mirror import render, pairs
        tail = "part of the original paragraph."
        ref = "Additional references: BBC News, NASA Science and UN News"
        article = dict(kind="model_final", status="ok",
                       original_text=f"First {tail}\n\n**{ref}**",
                       translated_text="这是段落的末尾。\n\n**其他参考资料**")
        rows = ["  " + tail, "", "  " + ref]
        def show(lines, *records):
            return [s for s, _ in render(lines, pairs(list(records)), 80)]
        self.assertEqual(show(rows, article), ["  这是段落的末尾。", "", "  其他参考资料"])
        self.assertEqual(show(rows[:1], article), rows[:1])
        other = dict(article, original_text=f"Different {tail}\n\n{ref}")
        self.assertEqual(show(rows, article, other)[0], rows[0])
        self.assertEqual(show(["  ⎿  output", ""] + rows, article)[2], rows[0])
        report = dict(article, original_text="# Report\n**Today**\n\n" + ref,
                      translated_text="# 简报\n**今天**\n\n其他参考资料")
        self.assertEqual(show(["● Report", "", "  Today", "", "  " + ref], report),
                         ["● 简报", "", "  今天", "", "  其他参考资料"])

    def test_cropped_text_with_divider_or_short_last_word(self):
        from terminal_mirror import pairs, render
        anchor = "Additional references from several independent publishers with full links"
        tail = "A short description of the verification limits."
        for middle in ("---", tail):
            record = dict(kind="model_final", status="ok",
                          original_text=f"News before the agreement expires\n\n{middle}\n\n{anchor}",
                          translated_text="停火协议到期\n\n" + ("---" if middle == "---" else "核实范围") + "\n\n参考来源")
            table = pairs([record])
            first = "  agreement expires" if middle == "---" else "  expires"
            rows = [first, "", "  " + middle, "", "  " + anchor]
            self.assertEqual(render(rows, table, 80)[0][0], "  停火协议到期")
            if middle == "---":
                self.assertEqual(render(rows, table, 80)[2][0], "  ---")
            self.assertEqual(render(rows[:-1], table, 80)[0][0], first)
            self.assertEqual(render([first, "", "  ⎿  output", "", rows[-1]], table, 80)[0][0], first)
            other = dict(record, original_text=record["original_text"].replace("News", "Report"))
            self.assertEqual(render(rows, pairs([record, other]), 80)[0][0], first)

        record = dict(kind="model_final", status="ok",
                      original_text="重要的觀測依據。\n\n---\n\n參考來源\n\n檢索過程\n\n" + anchor,
                      translated_text="重要的观测依据。\n\n---\n\n参考来源\n\n检索过程\n\n参考资料")
        lines = ["  的觀測依據。", "", "  ---", "", "  參考來源", "", "  檢索過程", "", "  " + anchor]
        self.assertEqual(render(lines, pairs([record]), 80)[0][0], "  重要的观测依据。")
        self.assertEqual(render(lines[:-1], pairs([record]), 80)[0][0], lines[0])

    def test_repeated_heading_between_two_long_paragraphs(self):
        from terminal_mirror import pairs, render
        body = "This is the complete first paragraph for this specific news article."
        end = "This is a separate paragraph describing remaining uncertainty."
        source = ["科學意義", body, "仍不確定之處", end, "科學意義", "Other content."]
        target = ["科学意义", "第一项研究", "仍不确定之处", "研究限制", "科学意义", "其他内容。"]
        record = dict(kind="model_final", status="ok", original_text="\n\n".join(source),
                      translated_text="\n\n".join(target))
        lines = "\n\n".join("  " + item for item in source[:4]).splitlines()
        table = pairs([record])
        self.assertEqual(render(lines, table, 90)[0][0], "  科学意义")
        self.assertEqual(render(lines[:-1], table, 90)[0][0], lines[0])
        lines[4] = "  ⎿  tool result"
        self.assertEqual(render(lines, table, 90)[0][0], lines[0])

    def test_paragraph_fit_reuses_space_without_losing_text(self):
        from terminal_mirror import fit_turn
        source = ["● Header", "", "  One", "  two", "  three"]
        for target in ("标题较长了\n\n正文", "标题\n正文"):
            rows = fit_turn(source, target, 8)
            self.assertEqual(len(rows), len(source))
            self.assertEqual("".join(rows), target.replace("\n", ""))

    def test_article_never_matches_across_tools_or_prompts(self):
        from terminal_mirror import pairs, render
        table = pairs([dict(kind="model_final", status="ok",
                            original_text="# Test\n\nNext", translated_text="测试\n\n下一个")])
        for marker in ("  ⎿  result", "❯ new prompt", "● Read(file)", "  ──────"):
            lines = ["● Test", "", marker, "  Next"]
            self.assertEqual([s for s, _ in render(lines, table, 80)], lines)

    def test_no_guessing_or_control_sequences(self):
        from terminal_mirror import cells, fit, pairs, render
        table = pairs([dict(kind="model_final", original_text="Hello.", translated_text="你好", status="error"),
                       dict(kind="user_inbound", original_text="预览", translated_text="Preview",
                            dispatch={"mode": "preview_only"})])
        self.assertEqual(table, {})
        rows = [v for v, _ in render(["● Hello.", "❯ Preview", "hello\x1b]52;c;data\x07"], table, 25)]
        self.assertEqual(rows[:2], ["● Hello.", "❯ Preview"])
        self.assertNotIn("\x1b", rows[-1])
        wrapped = fit("这是一条较长的中文回复", 7, 2)
        self.assertEqual(len(wrapped), 2)
        self.assertTrue(wrapped[-1].endswith("…"))
        self.assertTrue(all(cells(row) <= 7 for row in wrapped))

    def test_incremental_cache_only_replays_complete_turns(self):
        from terminal_mirror import Recent
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "mirror.jsonl"
            cache = Recent(path)
            self.assertFalse(cache.read())
            record = dict(kind="model_final", original_text="Hello", translated_text="你好", status="ok")
            path.write_text(json.dumps(record))
            self.assertFalse(cache.read())
            with path.open("a") as log:
                log.write("\n")
            self.assertEqual(cache.read()[("assistant", "Hello")], "你好")
            path.rename(path.with_suffix(".old"))
            path.write_text("{}\n")
            self.assertFalse(cache.read())

    def test_build_frame_diff_zero_flicker_synchronized_and_noop_when_unchanged(self):
        from terminal_mirror import SYNC_BEGIN, SYNC_END, build_frame_diff, clip_cells, cells

        rows = [("● 你好世界", "32"), ("plain ascii line", ""), ("", "")]
        # Unchanged frame must emit 0 bytes (zero I/O, zero flicker)
        self.assertEqual(build_frame_diff(rows, list(rows), width=20), b"")

        # Full repaint on resize uses DEC 2026 sync output + text BEFORE CSI K, never CSI 2K / CSI 2J
        frame = build_frame_diff(rows, [], width=20).decode("utf-8")
        self.assertTrue(frame.startswith(SYNC_BEGIN))
        self.assertTrue(frame.endswith(SYNC_END))
        self.assertNotIn("\033[2K", frame)
        self.assertNotIn("\033[2J", frame)
        self.assertIn("\033[1;1H\033[32m● 你好世界\033[0m\033[K", frame)
        self.assertIn("\033[2;1Hplain ascii line\033[K", frame)
        self.assertIn("\033[3;1H\033[K", frame)

        # Partial diff only redraws the single changed row
        rows2 = [rows[0], ("updated row", ""), rows[2]]
        diff_frame = build_frame_diff(rows2, rows, width=20).decode("utf-8")
        self.assertNotIn("你好世界", diff_frame)
        self.assertIn("\033[2;1Hupdated row\033[K", diff_frame)

        # Wide CJK clipping respects terminal cell width strictly
        clipped = clip_cells("中文测试宽度边界", 7)
        self.assertLessEqual(cells(clipped), 7)
        self.assertEqual(clipped, "中文测")

    def test_send_raw_key_requires_active_claude_pane_and_exact_pane_id(self):
        from unittest import mock

        disp = SandboxDispatcher(container="fclaude-sandbox", tmux_session="claude")
        seen_cmds: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            seen_cmds.append(cmd)
            class _R:
                returncode = 0
                stdout = ""
                stderr = ""
            return _R()

        # Non-claude foreground process must be refused
        with mock.patch.object(disp, "tmux_attached", return_value=True), \
             mock.patch.object(disp, "_active_pane", return_value=("%9", "bash", "200")):
            with self.assertRaises(RuntimeError):
                disp.send_raw_key("y")

        # Active claude pane must target exact pane_id (%9), never bare session name
        with mock.patch.object(disp, "tmux_attached", return_value=True), \
             mock.patch.object(disp, "_active_pane", return_value=("%9", "claude", "201")), \
             mock.patch("airlock_server.subprocess.run", side_effect=fake_run):
            res = disp.send_raw_key("y")
        self.assertEqual(res["pane_id"], "%9")
        self.assertTrue(any("-t" in c and "%9" in c and "y" in c for c in seen_cmds))

    def test_key_file_rejects_symlink(self):
        import os
        from unittest import mock

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {}, clear=True):
            real_key = Path(td) / "real.secret"
            real_key.write_text("secret-value\n")
            real_key.chmod(0o600)
            link_key = Path(td) / "link.secret"
            link_key.symlink_to(real_key)
            cfg = dict(base_url="http://127.0.0.1:1/v1", model="test", api_key_file=link_key)
            with self.assertRaises(TranslationError):
                OpenAICompatTranslator.from_env(cfg)


class OpenAITranslatorAndServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.calls: list[dict] = []
        self.drop_first_token = False
        parent = self

        class MockOpenAIHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_POST(self) -> None:  # noqa: N802
                n = int(self.headers.get("Content-Length") or "0")
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                parent.calls.append({"path": self.path, "auth": self.headers.get("Authorization"), "body": body})
                if getattr(parent, "failures", None):
                    self.send_response(parent.failures.pop(0))
                    self.send_header("Retry-After", getattr(parent, "retry_after", "1"))
                    self.end_headers()
                    return
                if self.path == "/v1/responses":
                    self.send_response(HTTPStatus.OK)
                    self.end_headers()
                    self.wfile.write(parent.responses_body)
                    return
                user_msg = body["messages"][-1]["content"]
                if parent.drop_first_token and len(parent.calls) == 1:
                    # Simulate LLM accidentally dropping a placeholder on attempt 1
                    reply = "已翻译但漏掉占位符"
                else:
                    reply = f"[TRANSLATED] {user_msg}"
                resp = json.dumps({"choices": [{"message": {"content": reply}}]}).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        self.mock_srv = HTTPServer(("127.0.0.1", 0), MockOpenAIHandler)
        self.mock_port = self.mock_srv.server_address[1]
        threading.Thread(target=self.mock_srv.serve_forever, daemon=True).start()

    def tearDown(self) -> None:
        self.mock_srv.shutdown()
        self.mock_srv.server_close()

    def test_transient_translation_retries_once_without_replaying_dispatch(self):
        from unittest import mock
        from terminal_mirror import format_status_badge
        tr = OpenAICompatTranslator(TranslatorConfig(base_url=f"http://127.0.0.1:{self.mock_port}/v1"))
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dispatcher = mock.Mock()
            dispatcher.send_tmux.return_value = {"mode": "tmux"}
            rt = AirlockRuntime("fixture", root, root / "mirror.jsonl", tr, dispatcher)

            def observe(delay):
                self.assertEqual(delay, 1)
                self.assertIn("重试中", format_status_badge(rt._state_path)[0])
                dispatcher.send_tmux.assert_not_called()
                return False

            self.failures = [503]
            with mock.patch.object(rt._stop, "wait", side_effect=observe):
                rt.dispatch_inbound("test retry")
            self.assertEqual(len(self.calls), 2)
            dispatcher.send_tmux.assert_called_once_with("[TRANSLATED] test retry", submit=True)
            self.assertIn("就绪", format_status_badge(rt._state_path)[0])
            dispatcher.reset_mock()
            for failures, delay, count in [([401], "1", 1), ([429], "60", 1), ([502, 502], "1", 2)]:
                self.calls.clear()
                self.failures, self.retry_after = failures, delay
                with mock.patch.object(rt._stop, "wait", return_value=False), self.assertRaises(TranslationError):
                    rt.dispatch_inbound("do not send")
                self.assertEqual(len(self.calls), count)
                dispatcher.send_tmux.assert_not_called()
                self.assertIn("翻译失败", format_status_badge(rt._state_path)[0])

    def test_preview_finish_does_not_hide_concurrent_reply(self):
        from unittest import mock
        from terminal_mirror import format_status_badge
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tr = mock.Mock()
            rt = AirlockRuntime("fixture", root, root / "mirror.jsonl", tr, mock.Mock())
            entered, release = threading.Event(), threading.Event()

            def translate(text, target_lang, direction):
                if direction == "to_mirror":
                    entered.set()
                    release.wait(3)
                else:
                    self.assertIn("×2", format_status_badge(rt._state_path)[0])
                return "translated"

            tr.translate.side_effect = translate
            worker = threading.Thread(target=rt._translate, args=("hello", "zh-CN", "to_mirror"))
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                rt.translate_inbound("test preview")
                self.assertIn("翻译中", format_status_badge(rt._state_path)[0])
            finally:
                release.set()
                worker.join(3)
            self.assertIn("就绪", format_status_badge(rt._state_path)[0])

    def test_responses_and_private_key_file(self):
        import os
        from unittest import mock

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {}, clear=True):
            key = Path(td) / "test.secret"
            key.write_text("local-fixture-key")
            key.chmod(0o644)
            cfg = dict(base_url=f"http://127.0.0.1:{self.mock_port}/v1",
                       model="test", wire_api="responses", api_key_file=key)
            with self.assertRaises(TranslationError):
                OpenAICompatTranslator.from_env(cfg)
            key.chmod(0o600)
            tr = OpenAICompatTranslator.from_env(cfg)
            self.assertNotIn("local-fixture-key", repr(tr.cfg))
            data = dict(id="response-test", model="test", status="completed",
                        output=[dict(type="reasoning"), dict(type="message", content=[
                            dict(type="output_text", text="你好")])])
            event = dict(type="response.completed", response=data)
            for body in (json.dumps(data), "data: " + json.dumps(event) + "\n\ndata: [DONE]"):
                self.responses_body = body.encode()
                self.assertEqual(tr.translate("Hello", "zh-CN"), "你好")
                call = self.calls[-1]
                self.assertEqual(call["auth"], "Bearer local-fixture-key")
                self.assertFalse(call["body"]["store"])
                prompt = call["body"]["input"][0]["content"]
                self.assertIn("Never answer", prompt)
                self.assertEqual(json.loads(prompt.splitlines()[-1]), "Hello")
            for bad in (dict(data, status="incomplete"), dict(data, model="other"),
                        dict(data, output=[]), {"error": "sensitive upstream details"}):
                self.responses_body = json.dumps(bad).encode()
                with self.assertRaises(TranslationError) as err:
                    tr.translate("Hello", "zh-CN")
                self.assertNotIn("sensitive", str(err.exception))

    def test_translator_shield_and_auto_repair_retry(self) -> None:
        self.drop_first_token = True
        tr = OpenAICompatTranslator(
            TranslatorConfig(
                base_url=f"http://127.0.0.1:{self.mock_port}/v1",
                api_key="test-key-123",
                model="gpt-6.3-test",
                timeout_sec=10.0,
            )
        )
        out = tr.translate("运行 `npm test` 并证明 $a^2+b^2=c^2$", target_lang="en-US", direction="to_sandbox")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0]["path"], "/v1/chat/completions")
        self.assertEqual(self.calls[0]["auth"], "Bearer test-key-123")
        self.assertIn("`npm test`", out)
        self.assertIn("$a^2+b^2=c^2$", out)

    def test_airlock_http_server_auth_translate_and_end_to_end_mirror(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            td_path = Path(td)
            proj_dir = td_path / "projects" / "-workspace"
            proj_dir.mkdir(parents=True)
            mirror_log = td_path / "mirror.jsonl"

            tr = OpenAICompatTranslator(
                TranslatorConfig(
                    base_url=f"http://127.0.0.1:{self.mock_port}",
                    api_key="host-only-secret",
                    model="gpt-6.3-test",
                )
            )

            class FakeDispatcher(SandboxDispatcher):
                def __init__(self) -> None:
                    super().__init__()
                    self.sent: list[str] = []

                def container_state(self) -> dict:
                    return {"running": True, "paused": False, "status": "running", "runtime": "runsc-stealth"}

                def container_running(self) -> bool:
                    return True

                def tmux_attached(self) -> bool:
                    return True

                def capture_tmux_screen(self, lines: int = 80) -> dict:
                    return {
                        "attached": True,
                        "session": "claude",
                        "screen": "Bash(pytest -q)\nDo you want to proceed? [y/n]",
                        "needs_attention": True,
                        "attention_hint": "Do you want to proceed?",
                    }

                def unpause_sandbox(self) -> dict:
                    return {"container": "fclaude-sandbox", "paused": False}

                def send_tmux(self, text: str, submit: bool = True) -> dict:
                    self.sent.append(text)
                    return {"mode": "tmux", "submitted": submit}

            disp = FakeDispatcher()
            rt = AirlockRuntime(
                profile_name="tw-res-dev",
                projects_dir=td_path / "projects",
                mirror_log=mirror_log,
                translator=tr,
                dispatcher=disp,
                settle_seconds=0.1,
                idle_flush_seconds=0.5,
                token="fixed-test-token",
            )
            rt.start()
            srv = AirlockServer(("127.0.0.1", 0), make_handler(rt, 0))
            port = srv.server_address[1]
            # Re-bind handler with actual port for origin check
            srv.RequestHandlerClass = make_handler(rt, port)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

            try:
                # 1. Unauthenticated request rejected with 401
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    opener.open(f"http://127.0.0.1:{port}/api/status", timeout=5)
                self.assertEqual(ctx.exception.code, 401)

                # 2. Cross-origin POST rejected with 403
                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/translate",
                    data=json.dumps({"text": "hello"}).encode(),
                    headers={
                        "Authorization": "Bearer fixed-test-token",
                        "Origin": "https://evil.example",
                        "Content-Type": "application/json",
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    opener.open(bad_req, timeout=5)
                self.assertEqual(ctx2.exception.code, 403)

                # 3. Authenticated inbound translate & send into fake tmux
                send_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/send",
                    data=json.dumps({"text": "请检查 `git diff` 中的边界条件", "mode": "tmux"}).encode(),
                    headers={"Authorization": "Bearer fixed-test-token", "Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(send_req, timeout=5) as resp:
                    sent_obj = json.loads(resp.read().decode())
                self.assertEqual(len(disp.sent), 1)
                self.assertIn("`git diff`", disp.sent[0])
                self.assertFalse(sent_obj["passthrough"])

                # 4. Write a simulated final model output to transcript JSONL -> watcher auto-translates
                (proj_dir / "s1.jsonl").write_text(
                    json.dumps({
                        "type": "assistant",
                        "sessionId": "s1",
                        "message": {
                            "id": "m_done",
                            "role": "assistant",
                            "stop_reason": "end_turn",
                            "content": [{"type": "text", "text": "The bound holds for all $n \\ge 2$."}],
                        },
                    }) + "\n",
                    encoding="utf-8",
                )
                found = None
                for _ in range(30):
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/api/history",
                        headers={"Authorization": "Bearer fixed-test-token"},
                    )
                    with opener.open(req, timeout=5) as resp:
                        items = json.loads(resp.read().decode())["items"]
                    finals = [x for x in items if x.get("kind") == "model_final"]
                    if finals:
                        found = finals[0]
                        break
                    time.sleep(0.2)
                self.assertIsNotNone(found)
                self.assertEqual(found["status"], "ok")
                self.assertIn("$n \\ge 2$", found["translated_text"])

                # 5. Re-translate historical card on demand into zh-TW
                re_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/retranslate",
                    data=json.dumps({"message_id": "m_done", "mirror_language": "zh-TW"}).encode(),
                    headers={"Authorization": "Bearer fixed-test-token", "Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(re_req, timeout=5) as resp:
                    re_item = json.loads(resp.read().decode())
                self.assertEqual(re_item["target_lang"], "zh-TW")
                self.assertEqual(re_item["retranslated_of"], "m_done")
                self.assertIn("$n \\ge 2$", re_item["translated_text"])

                # 6. Test translator health ping, tmux-screen attention, ops & resume
                ping_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/test-translator",
                    data=b"{}",
                    headers={"Authorization": "Bearer fixed-test-token", "Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(ping_req, timeout=5) as resp:
                    ping_res = json.loads(resp.read().decode())
                self.assertTrue(ping_res["ok"])
                self.assertIn("`git status`", ping_res["sample_out"])

                scr_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/tmux-screen",
                    headers={"Authorization": "Bearer fixed-test-token"},
                )
                with opener.open(scr_req, timeout=5) as resp:
                    scr = json.loads(resp.read().decode())
                self.assertTrue(scr["needs_attention"])

                ops_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/ops",
                    headers={"Authorization": "Bearer fixed-test-token"},
                )
                with opener.open(ops_req, timeout=5) as resp:
                    ops = json.loads(resp.read().decode())
                self.assertEqual(ops["sandbox"]["runtime"], "runsc-stealth")

                res_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/resume",
                    data=b"{}",
                    headers={"Authorization": "Bearer fixed-test-token", "Content-Type": "application/json"},
                    method="POST",
                )
                with opener.open(res_req, timeout=5) as resp:
                    self.assertFalse(json.loads(resp.read().decode())["paused"])

                # 7. Studio UI HTML loaded cleanly from airlock_ui.html
                ui_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/",
                    headers={"Authorization": "Bearer fixed-test-token"},
                )
                with opener.open(ui_req, timeout=5) as resp:
                    html = resp.read().decode("utf-8")
                self.assertIn("Prism 棱镜", html)
                self.assertIn("棱镜双语镜像 · Prism Mirror", html)
                self.assertIn("katex.min.js", html)
            finally:
                rt.stop()
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
