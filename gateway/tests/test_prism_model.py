"""No upstream traffic. Verify the optional local model adapter's boundaries."""

import json
import os
import secrets
import socket
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
import prism_wire
from airlock_core import OpenAICompatTranslator, TranslationError
from prism_cloud import model


class ModelListenerTests(unittest.IsolatedAsyncioTestCase):
    async def test_model_listener_is_opt_in_and_loopback_only(self):
        for enabled in (False, True):
            listener = AsyncMock()
            with (
                patch.object(prism_wire.os.path, "isfile", return_value=enabled),
                patch.object(
                    prism_wire.asyncio, "start_server", return_value=listener
                ) as bind,
            ):
                await prism_wire.serve()
                ports = [prism_wire.PORT] + ([prism_wire.PORT + 1] if enabled else [])
                self.assertEqual(
                    [call.args[1:] for call in bind.await_args_list],
                    [("127.0.0.1", port) for port in ports],
                )
                if enabled:
                    with patch.object(prism_wire, "bridge") as bridge:
                        await bind.await_args_list[1].args[0](None, None)
                        bridge.assert_awaited_once_with(None, None, "model.sock")


class ModelTests(unittest.TestCase):
    def test_luna_template_uses_separate_private_key(self):
        template = Path(model.__file__).with_name("translation.env.example").read_text()
        with tempfile.TemporaryDirectory() as folder:
            key = Path(folder) / "luna.key"
            key.write_text(secrets.token_hex())
            key.chmod(0o600)
            lines = template.replace("@CONFIG_DIR@", folder).splitlines()
            cfg = dict(line.split("=", 1) for line in lines)
            self.assertNotIn("FCLAUDE_TRANSLATE_API_KEY", cfg)
            with patch.dict(os.environ, cfg, clear=True):
                translator = OpenAICompatTranslator.from_env()
                self.assertEqual(translator.cfg.model, "gpt-6-luna")
                self.assertTrue(translator.cfg.direct_host_egress)
                self.assertEqual(
                    translator._endpoint_url(), "https://api.openai.com/v1/responses"
                )
                self.assertTrue(translator.cfg.api_key == key.read_text())
                key.chmod(0o644)
                with self.assertRaises(TranslationError):
                    OpenAICompatTranslator.from_env()

    def test_no_host_fallback(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(model, "NET", Path(folder)),
            patch.object(socket, "create_connection") as direct,
        ):
            with self.assertRaises(OSError):
                model.send(
                    {"host": "example.invalid", "provider": secrets.token_hex()}, {}
                )
            direct.assert_not_called()

    def test_authentication_and_model_scope(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(model, "send") as provider,
        ):
            path = str(Path(folder) / "model.sock")
            with model.LocalServer(path, model.Handler) as server:
                token = secrets.token_hex()
                server.cfg = {"token": token, "provider": secrets.token_hex()}
                thread = threading.Thread(
                    target=server.serve_forever, args=(0.02,), daemon=True
                )
                thread.start()
                try:

                    def call(key, name):
                        body = json.dumps(
                            {"model": name, "messages": [], "stream": True}
                        ).encode()
                        request = (
                            f"POST /v1/messages HTTP/1.1\r\nAuthorization: Bearer {key}\r\n"
                            f"Content-Length: {len(body)}\r\n\r\n"
                        ).encode()
                        with socket.socket(socket.AF_UNIX) as client:
                            client.settimeout(3)
                            client.connect(path)
                            client.sendall(request + body)
                            with client.makefile("rb") as reply:
                                result = reply.read()
                        self.assertNotIn(server.cfg["provider"].encode(), result)
                        return result

                    self.assertIn(b"401 Unauthorized", call("wrong", model.MODEL))
                    self.assertIn(b"400 Bad Request", call(token, "other"))
                    provider.assert_not_called()
                    provider.return_value = (200, {"model": "other"})
                    self.assertIn(b"502 Bad Gateway", call(token, model.MODEL))
                    provider.return_value = (
                        200,
                        {
                            "model": model.MODEL,
                            "output": [
                                {
                                    "type": "message",
                                    "content": [
                                        {"type": "output_text", "text": "answer"}
                                    ],
                                }
                            ],
                        },
                    )
                    reply = call(token, model.MODEL)
                    self.assertIn(b"event: message_stop", reply)
                    self.assertIn(b"answer", reply)
                finally:
                    server.shutdown()
                    thread.join(3)

    def test_hosted_search_roundtrip(self):
        web = dict(type="web_search_20250305", name="web_search", max_uses=1,
                   allowed_domains=["science.nasa.gov"])
        messages = [{"role": "user", "content": "NASA Webb"}]
        req = model.convert(dict(messages=messages, tools=[web],
                                 tool_choice=dict(type="tool", name="web_search")))
        self.assertEqual(req["tools"], [dict(type="web_search",
                         filters=dict(allowed_domains=["science.nasa.gov"]))])
        self.assertEqual(req["tool_choice"], {"type": "web_search"})
        self.assertEqual(req["include"], ["web_search_call.action.sources"])
        self.assertEqual(req["max_tool_calls"], 1)
        url = "https://science.nasa.gov/mission/webb/"
        action = dict(type="search", query="NASA Webb", sources=[dict(url=url),
                      dict(url="javascript:void(0)")])
        citation = dict(type="url_citation", title="NASA", url=url)
        text = dict(type="output_text", text="See NASA.", annotations=[citation])
        obj = dict(model=model.MODEL, output=[
            dict(type="web_search_call", status="completed", action=action),
            dict(type="message", content=[text])])
        answer = model.translate(obj, req)
        use, result, message = answer["content"]
        self.assertEqual(use["type"], "server_tool_use")
        self.assertEqual(result["type"], "web_search_tool_result")
        self.assertEqual(use["id"], result["tool_use_id"])
        self.assertEqual(result["content"], [dict(type="web_search_result", url=url, title="NASA")])
        self.assertEqual(answer["stop_reason"], "end_turn")
        self.assertEqual(answer["usage"]["server_tool_use"]["web_search_requests"], 1)
        events = [json.loads(line[6:]) for line in model.events_for(answer).splitlines()
                  if line.startswith(b"data: ")]
        self.assertEqual([e["type"] for e in events if e.get("index")==1],
                         ["content_block_start","content_block_stop"])
        self.assertEqual(events[-1]["type"], "message_stop")
        history = model.convert(dict(messages=messages + [answer]))["input"]
        self.assertIn(url, history[-2]["content"])
        self.assertEqual(history[-1]["content"], message["text"])
        with self.assertRaises(ValueError):
            model.translate(obj, {})

    def test_web_search_does_not_authorize_local_function(self):
        web = dict(type="web_search_20260209", name="web_search", blocked_domains=["example.org"])
        fn = dict(name="WebSearch", input_schema={"type":"object"})
        req = model.convert(dict(messages=[], tools=[web,fn]))
        self.assertEqual(req["tools"][0]["filters"]["blocked_domains"], ["example.org"])
        self.assertEqual(req["tools"][1]["type"], "function")
        call = dict(type="function_call", name="web_search", arguments="{}", call_id="c")
        with self.assertRaises(ValueError):
            model.translate(dict(model=model.MODEL, output=[call]), req)
        call["name"] = fn["name"]
        self.assertEqual(model.translate(dict(model=model.MODEL, output=[call]), req)["stop_reason"],
                         "tool_use")

    def search_rounds(self, *outputs, prompt="Latest science news", options=None, choice=None, fallback=None):
        messages = [dict(role="user", content=prompt)]
        for n, output in enumerate(outputs):
            args = dict(query=f"science topic {n}", **(options or {}))
            messages.append(dict(role="assistant", content=[
                dict(type="tool_use", name="WebSearch", id=str(n), input=args)]))
            messages.append(dict(role="user", content=[
                dict(type="tool_result", tool_use_id=str(n), content=output)]))
        return model.convert(dict(messages=messages, tools=[dict(name="WebSearch", input_schema={})],
                                  tool_choice=choice, system="Keep response language."), fallback=fallback)

    def test_recover_empty_and_listing_results(self):
        prefix = 'Web search results for query: "science"\n\n'
        empty = prefix + "No links found.\n"
        listing = prefix + 'Links: [{"url":"https://techcrunch.com/2026/12/page/2/"}]\n\nNo articles.'
        for output, hint in ((empty, "DIFFERENT"), (listing, "exact headline")):
            req = self.search_rounds(output)
            self.assertEqual(req["tool_choice"], {"type":"function", "name":"WebSearch"})
            self.assertIn(hint, req["instructions"])
            self.assertTrue(req["instructions"].startswith("Keep response language."))
        self.assertIn("tool_choice", self.search_rounds(empty, listing))
        self.assertNotIn("tool_choice", self.search_rounds(empty, listing, empty))
        self.assertNotIn("tool_choice", self.search_rounds(empty, options={"allowed_domains":["nasa.gov"]}))
        self.assertNotIn("tool_choice", self.search_rounds(empty, options={"blocked_domains":["example.com"]}))
        self.assertEqual(self.search_rounds(listing, choice={"type":"none"})["tool_choice"], "none")
        self.assertNotIn("tool_choice", self.search_rounds(empty, prompt="Search only once"))
        self.assertNotIn("tool_choice", self.search_rounds(listing, prompt="Find the homepage"))
        self.assertNotIn("tool_choice", self.search_rounds("Tool error: timeout"))
        self.assertNotIn("tool_choice", self.search_rounds(prefix+"Links: [invalid]"))
        self.assertNotIn("tool_choice", self.search_rounds(
            prefix+'Links: [{"url":"https://www.channelnewsasia.com/asia"},{"url":"https://apnews.com/article/abc"}]'))

    def test_keenable_only_after_two_unsuccessful_retries(self):
        from unittest.mock import Mock

        empty = 'Web search results for query: "topic"\n\nNo links found.'
        listing = 'Web search results for query: "topic"\nLinks: [{"url":"https://apnews.com/"}]'
        article = listing.replace('apnews.com/', 'apnews.com/article/story')
        fallback = Mock(return_value=[{"url": "https://apnews.com/article/example"}])
        for results in [(empty,), (empty, listing), (empty, listing, article),
                        (empty, article, empty, empty), (empty,) * 4, (empty, empty, "Tool error: denied")]:
            self.search_rounds(*results, fallback=fallback)
        for prompt in ("Look up a package", "Latest news only via WebSearch", "新闻只搜一次",
                       "News without Keenable", "新聞僅使用指定來源"):
            self.search_rounds(empty, empty, empty, prompt=prompt, fallback=fallback)
        for opt in ({"allowed_domains": ["example.org"]}, {"blocked_domains": ["example.org"]}):
            self.search_rounds(empty, empty, empty, options=opt, fallback=fallback)
        self.search_rounds(empty, empty, empty, choice={"type": "none"}, fallback=fallback)
        fallback.assert_not_called()
        req = self.search_rounds(empty, listing, empty, fallback=fallback)
        fallback.assert_called_once_with("science topic 2")
        self.assertNotIn("tool_choice", req)
        self.assertIn("Keenable", req["input"][-1]["output"])
        self.assertNotIn("apnews.com", req["instructions"])
        self.assertIn("apnews.com/article/example", req["input"][-1]["output"])

    def test_keenable_is_private_bounded_and_optional(self):
        sample = ("session_id: private\nTitle: Index\nURL: https://apnews.com/\nID: srh_abc.1\n"
                  "Title: Article\nURL: https://apnews.com/article/example\nID: srh_abc.2\n"
                  "Published: 2026-12-18\nSnippets:\n[story](https://untrusted.com/) " + "a" * 650)
        data = dict(id=1, result=dict(content=[dict(type="text", text=sample)]))
        with tempfile.TemporaryDirectory() as folder, patch.object(model, "KEENABLE_FILE", Path(folder)/"key"), \
                patch.object(model, "keenable_connection") as connection:
            key = model.KEENABLE_FILE
            self.assertEqual(model.keenable_search("news"), [])
            key.write_text("public")
            key.chmod(0o644)
            self.assertEqual(model.keenable_search("news"), [])
            key.chmod(0o600)
            key.write_text("invalid")
            self.assertEqual(model.keenable_search("news"), [])
            connection.assert_not_called()
            key.write_text("public")
            conn = connection.return_value
            resp = conn.getresponse.return_value
            resp.status = 200
            resp.read.return_value = json.dumps(data).encode()
            stories = model.keenable_search("public news")
            self.assertEqual(len(stories), 1)
            self.assertEqual(stories[0]["date"], "2026-12-18")
            self.assertLessEqual(len(stories[0]["excerpt"]), 480)
            self.assertNotIn("private", str(stories))
            self.assertNotIn("untrusted.com", str(stories))
            method, path, body, headers = conn.request.call_args.args
            self.assertEqual((method, path), ("POST", "/mcp"))
            self.assertNotIn("X-API-Key", headers)
            self.assertEqual(json.loads(body)["params"]["arguments"], {"query":"public news","max_results":10})
            key.write_text("keen_" + secrets.token_hex(32))
            resp.status = 429
            self.assertEqual(model.keenable_search("news"), [])
            self.assertEqual(conn.request.call_args.args[-1]["X-API-Key"], key.read_text())
            resp.status = 200
            for body in [b"{", b"0"*262145, b'{"id":1,"error":{}}', b'{"id":1,"result":null}']:
                resp.read.return_value = body
                self.assertEqual(model.keenable_search("news"), [])
            conn.connect.side_effect = TimeoutError()
            self.assertEqual(model.keenable_search("news"), [])
            conn.close.assert_called()

    def test_keenable_prefers_dated_articles_over_media_and_social_posts(self):
        def record(url, dated=True):
            date = "Published: 2026-12-18\n" if dated else ""
            return f"Title: Evidence\nURL: {url}\nID: srh_abc.2\n{date}Snippets:\nTitle text\n"

        url = "https://example.org/news/webb-spots-early-stars"
        media = ["https://science.nasa.gov/asset/webb/image-of-the-first-stars",
                 "https://x.com/NASAWebb/status/123456789", "https://example.org/pic-123456.png"]
        sample = "".join(record(x) for x in media) + record(url+"-old", False) + record(url)*2
        rows = model.keenable_articles([{"type": "text", "text": sample}])
        self.assertEqual([row["url"] for row in rows], [url])

    def test_public_news_query(self):
        for q in ["token abcd", "api_key foo", "name@example.org", "a"*360, "https://example.com",
                  "sample\nexample", "localhost", "密码", "公司内网"]:
            self.assertFalse(model.public_news_query("新闻", q))
        self.assertTrue(model.public_news_query("最新新聞", "NASA Webb 2026"))
        self.assertTrue(model.public_news_query("ニュース", "NASA Webb 2026"))

    def test_news_link_kinds(self):
        for path in ["www.channelnewsasia.com/asia", "techcrunch.com/2026/12/page/2/",
                     "www.theguardian.com/environment/environment%2Btone/news", "example.org/?utm_source=test"]:
            self.assertEqual(model.news_link_kind("https://"+path), "index")
        for path in ["www.channelnewsasia.com/asia/news-123456", "techcrunch.com/2026/12/26/a-story/",
                     "www.theguardian.com/environment/2026/dec/26/el-nino", "example.org/?p=99999"]:
            self.assertEqual(model.news_link_kind("https://"+path), "story")
        self.assertIsNone(model.news_link_kind("javascript:alert(1)"))
        self.assertIsNone(model.news_link_kind("https://[bad"))

    def test_undeclared_tool_rejected(self):
        obj = {
            "model": model.MODEL,
            "output": [
                {
                    "type": "function_call",
                    "arguments": "{}",
                    "name": "unknown",
                    "call_id": "call",
                }
            ],
        }
        with self.assertRaises(ValueError):
            model.translate(obj, {"tools": []})


if __name__ == "__main__":
    unittest.main()
