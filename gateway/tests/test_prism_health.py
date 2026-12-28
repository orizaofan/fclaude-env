import json
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import prism_health as health
import prism_runsc
from prism_cloud import model
from prism_sessions import Images


class Vision(unittest.TestCase):
    def setUp(self):
        self.image = {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": "image/png",
                "data": health.challenge()[1],
            },
        }
        self.text = {"type": "text", "text": "Read this"}

    def convert(self, *parts):
        return model.convert({"messages": [{"role": "user", "content": parts}]})[
            "input"
        ]

    def test_prism_png_and_multiple_images(self):
        data = self.image["source"]["data"]
        cache = Images()
        marker = cache.add(data)["marker"]
        self.assertEqual(len(cache.resolve(marker)), 1)
        parts = self.convert(self.text, self.image, self.image)[0]["content"]
        self.assertEqual(
            [x["type"] for x in parts], ["input_text", "input_image", "input_image"]
        )
        self.assertEqual(parts[1]["image_url"], "data:image/png;base64," + data)

    def test_tool_and_text_order(self):
        msgs = self.convert(
            self.text,
            {
                "type": "tool_result",
                "tool_use_id": "read",
                "content": [self.text, self.image],
            },
            self.text,
        )
        self.assertEqual(len(msgs), 3)
        self.assertEqual(msgs[1]["call_id"], "read")
        self.assertEqual(
            [x["type"] for x in msgs[1]["output"]], ["input_text", "input_image"]
        )

    def test_invalid_source(self):
        for change in [
            {"type": "url"},
            {"data": "invalid!"},
            {"media_type": "image/jpeg"},
            {"media_type": "image/svg+xml"},
            {"data": "a" * ((12 << 20) + 1)},
        ]:
            with self.assertRaises(ValueError):
                self.convert(
                    dict(self.image, source=dict(self.image["source"], **change))
                )


class Diagnostics(unittest.TestCase):
    def api(self, method, path, payload=None):
        return {
            "/api/status": {
                "profile": "prism-standard",
                "sandbox_running": True,
                "sandbox_paused": False,
                "sandbox_runtime": "runc",
                "translator_configured": True,
                "translator_model": "gpt-6-luna",
            },
            "/api/network": {"network": self.network},
            "/api/translate": {"translated_text": "a blue cat"},
        }[path]

    def test_offline_skips_model_and_translation(self):
        for self.network in ("missing", "invalid", "blocked", "unsafe"):
            with (
                patch.object(health, "isolation", return_value=True),
                patch.object(health, "client") as call,
            ):
                result = health.diagnose(self.api)
                self.assertNotEqual(result["proxy"], "ok")
                self.assertEqual(result["translation"], "skip")
                call.assert_not_called()

    def test_real_answer_required(self):
        self.network = "passed"
        with (
            patch.object(health, "isolation", return_value=True),
            patch.object(health, "challenge", return_value=("GRRY", "data")),
            patch.object(health.secrets, "token_hex", return_value="abcdefgh"),
            patch.object(
                health, "client", side_effect=["configured", "abcdefgh", "wrong"]
            ),
        ):
            result = health.diagnose(self.api)
            self.assertEqual(result["model"], "ok")
            self.assertEqual(result["image"], "failed")
            self.assertEqual(result["translation"], "ok")

    def test_runtime_keeps_default(self):
        original = {
            "default-runtime": "runc",
            "runtimes": {"other": {"path": "/other"}},
        }
        updated = json.loads(prism_runsc.merge(json.dumps(original)))
        self.assertEqual(
            updated["runtimes"].pop("prism-runsc")["runtimeArgs"], ["--host-uds=open"]
        )
        self.assertEqual(updated, original)
        with self.assertRaises(ValueError):
            prism_runsc.merge('{"runtimes":{"prism-runsc":{}}}')

    def test_acceptance_never_conflates_installed_with_live(self):
        report = dict.fromkeys(health.LABELS, "ok")
        report["runtime"] = "prism-runsc"
        self.assertEqual(health.acceptance(report), "complete")
        for field, state, expected in [
            ("model", "missing", "partial"),
            ("translation", "failed", "failed"),
            ("proxy", "offline", "offline"),
            ("image", "skip", "failed"),
            ("runtime", "other", "failed"),
            ("isolation", "failed", "failed"),
        ]:
            self.assertEqual(health.acceptance({**report, field: state}), expected)
        self.assertNotIn("private", str(health.summary(dict(report, runtime="private"))))
        with self.assertRaises(ValueError):
            health.summary(dict(report, private="data"))
