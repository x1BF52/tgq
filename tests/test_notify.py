import json
import os
import unittest
import urllib.error
import urllib.request
from unittest import mock

from tgq_cli import notify


class FakeResponse:
    def __init__(self, body="", status=200, headers=None):
        if isinstance(body, bytes):
            self._body = body
        else:
            self._body = str(body).encode("utf-8")
        self.status = status
        self.headers = headers if headers is not None else {"Content-Type": "application/json"}
        self.closed = False

    def read(self):
        return self._body

    def close(self):
        self.closed = True

    def getcode(self):
        return self.status


class FakeOpener:
    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        if not self.responses:
            raise AssertionError(f"unexpected request: {req.full_url}")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        if callable(item):
            item = item(req)
        return item


def request_json(req):
    return json.loads(req.data.decode("utf-8"))


def request_headers(req):
    return {str(k).lower(): str(v) for k, v in req.headers.items()}


def token_response(token="tok1", expires_in=7200):
    return FakeResponse(
        json.dumps({"access_token": token, "expires_in": expires_in}),
        status=200,
    )


class NotifyTests(unittest.TestCase):
    def setUp(self):
        notify.reset_qq_cache()

    def tearDown(self):
        notify.reset_qq_cache()

    def qq_cfg(self, **overrides):
        cfg = {
            "app_id": "app1",
            "app_secret": "secret1",
            "scene": "c2c",
            "target": "user1",
            "sandbox": False,
            "markdown": False,
            "sanitize_urls": True,
            "token_url": "",
            "server": "",
        }
        cfg.update(overrides)
        return cfg

    def test_is_valid_https_url(self):
        for url in (
            "https://example.com",
            "https://api.bot.qq.com/path?x=1",
            "HTTPS://EXAMPLE.COM/x",
        ):
            self.assertTrue(notify.is_valid_https_url(url), url)
        for url in (
            "",
            "   ",
            "http://example.com",
            "ftp://example.com",
            "https://",
            "https:///path",
            "https://user:pass@example.com/path",
            "https://exa mple.com/x",
            "https://example.com:99999/x",
            "not a url",
        ):
            self.assertFalse(notify.is_valid_https_url(url), url)

    def test_sanitize_qq_urls(self):
        text = "看 https://example.com/a?b=1 和 www.test.org/x 结束"
        out = notify.sanitize_qq_urls(text)
        self.assertNotIn("https://example.com", out)
        self.assertNotIn("www.test.org", out)
        self.assertIn("https:\u200b//example.\u200bcom/a?b=1", out)
        self.assertIn("www.\u200btest.\u200borg/x", out)
        self.assertTrue(out.startswith("看 "))
        self.assertTrue(out.endswith(" 结束"))
        self.assertEqual(notify.sanitize_qq_urls("无链接"), "无链接")

    def test_format_qq_markdown(self):
        self.assertEqual(notify.format_qq_markdown("Title", "Body"), "### Title\n\nBody")
        self.assertEqual(notify.format_qq_markdown("  Title  ", ""), "### Title")
        self.assertEqual(notify.format_qq_markdown("", "Body"), "Body")
        self.assertEqual(notify.format_qq_markdown("", ""), "")
        self.assertEqual(notify.format_qq_markdown(None, None), "")

    def test_qq_bot_rejects_invalid_token_url_and_server(self):
        opener = FakeOpener()
        cases = [
            ({"token_url": "http://api.bot.qq.com/app/getAppAccessToken"}, "invalid HTTPS URL"),
            ({"token_url": "https://evil.example/tok"}, "invalid token_url host"),
            ({"server": "http://api.bot.qq.com"}, "invalid HTTPS URL"),
            ({"server": "ftp://api.bot.qq.com"}, "invalid HTTPS URL"),
        ]
        for overrides, expected in cases:
            with self.subTest(overrides=overrides):
                res = notify.send_qq_bot(self.qq_cfg(**overrides), "T", "B", opener=opener)
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"], expected)
        self.assertEqual(opener.requests, [])

        direct = notify.qq_access_token(
            {
                "app_id": "app1",
                "app_secret": "secret1",
                "token_url": "https://evil.example/tok",
            },
            opener=opener,
        )
        self.assertFalse(direct["ok"])
        self.assertEqual(direct["error"], "invalid token_url host")
        self.assertEqual(opener.requests, [])

    def test_qq_access_token_fetches_and_caches(self):
        cfg = {"app_id": "app1", "app_secret": "secret1"}
        opener = FakeOpener([token_response("tokA", 7200)])
        first = notify.qq_access_token(cfg, opener=opener)
        second = notify.qq_access_token(cfg, opener=opener)
        self.assertTrue(first["ok"])
        self.assertEqual(first["token"], "tokA")
        self.assertEqual(second, {"ok": True, "token": "tokA"})
        self.assertEqual(len(opener.requests), 1)
        req = opener.requests[0]
        self.assertEqual(req.full_url, notify.QQ_TOKEN_URL)
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(request_json(req), {"appId": "app1", "clientSecret": "secret1"})

    def test_qq_access_token_short_ttl_is_still_cached(self):
        cfg = {"app_id": "app1", "app_secret": "secret1"}
        opener = FakeOpener([token_response("tokShort", 30)])
        first = notify.qq_access_token(cfg, opener=opener)
        second = notify.qq_access_token(cfg, opener=opener)
        self.assertTrue(first["ok"])
        self.assertEqual(first["token"], "tokShort")
        self.assertEqual(second, {"ok": True, "token": "tokShort"})
        self.assertEqual(len(opener.requests), 1)

    def test_qq_bot_401_refreshes_token_once(self):
        opener = FakeOpener(
            [
                token_response("oldtok"),
                FakeResponse('{"code": 401}', status=401),
                token_response("newtok"),
                FakeResponse('{"code": 0}', status=200),
            ]
        )
        res = notify.send_qq_bot(self.qq_cfg(), "Title", "Body", opener=opener)
        self.assertTrue(res["ok"])
        self.assertEqual(len(opener.requests), 4)
        self.assertEqual(opener.requests[0].full_url, notify.QQ_TOKEN_URL)
        self.assertEqual(opener.requests[2].full_url, notify.QQ_TOKEN_URL)
        self.assertEqual(
            request_headers(opener.requests[1])["authorization"], "QQBot oldtok"
        )
        self.assertEqual(
            request_headers(opener.requests[3])["authorization"], "QQBot newtok"
        )

    def test_qq_bot_string_auth_code_refreshes_token_once(self):
        opener = FakeOpener(
            [
                token_response("oldtok"),
                FakeResponse(
                    '{"code": "11244", "message": "invalid token"}', status=200
                ),
                token_response("newtok"),
                FakeResponse('{"code": 0}', status=200),
            ]
        )
        res = notify.send_qq_bot(self.qq_cfg(), "Title", "Body", opener=opener)
        self.assertTrue(res["ok"])
        self.assertEqual(len(opener.requests), 4)
        self.assertEqual(
            request_headers(opener.requests[1])["authorization"], "QQBot oldtok"
        )
        self.assertEqual(
            request_headers(opener.requests[3])["authorization"], "QQBot newtok"
        )

    def test_qq_bot_scene_routing(self):
        expected_paths = {
            "c2c": "/v2/users/target%2F1/messages",
            "group": "/v2/groups/target%2F1/messages",
            "channel": "/channels/target%2F1/messages",
            "dms": "/dms/target%2F1/messages",
        }
        for scene, expected_path in expected_paths.items():
            with self.subTest(scene=scene):
                notify.reset_qq_cache()
                opener = FakeOpener(
                    [token_response("tok"), FakeResponse('{"code": 0}', status=200)]
                )
                cfg = self.qq_cfg(
                    scene=scene,
                    target="target/1",
                    markdown=False,
                    sanitize_urls=False,
                )
                res = notify.send_qq_bot(cfg, "T", "B", opener=opener)
                self.assertTrue(res["ok"], res)
                self.assertEqual(len(opener.requests), 2)
                self.assertEqual(
                    opener.requests[1].full_url,
                    "https://api.bot.qq.com" + expected_path,
                )
                payload = request_json(opener.requests[1])
                if scene in ("c2c", "group"):
                    self.assertEqual(payload, {"msg_type": 0, "content": "T\nB"})
                else:
                    self.assertEqual(payload, {"content": "T\nB"})

    def test_qq_bot_sandbox_routing(self):
        opener = FakeOpener(
            [token_response("tok"), FakeResponse('{"code": 0}', status=200)]
        )
        res = notify.send_qq_bot(
            self.qq_cfg(sandbox=True, scene="c2c", target="u1"),
            "T",
            "B",
            opener=opener,
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(
            opener.requests[1].full_url,
            "https://sandbox.api.sgroup.qq.com/v2/users/u1/messages",
        )
        self.assertEqual(opener.requests[0].full_url, notify.QQ_TOKEN_URL)

    def test_qq_bot_2xx_invalid_json_fails(self):
        opener = FakeOpener(
            [
                token_response("tok"),
                FakeResponse(
                    "not-json", status=200, headers={"Content-Type": "text/plain"}
                ),
            ]
        )
        res = notify.send_qq_bot(self.qq_cfg(), "T", "B", opener=opener)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], 200)
        self.assertEqual(res["error"], "invalid json response")

    def test_qq_bot_2xx_business_error_without_message(self):
        opener = FakeOpener(
            [
                token_response("tok"),
                FakeResponse('{"code": 9999}', status=200),
            ]
        )
        res = notify.send_qq_bot(self.qq_cfg(), "T", "B", opener=opener)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], 200)
        self.assertEqual(res["error"], "code 9999")

    def test_qq_bot_markdown_no_fallback_on_429_or_500(self):
        for status in (429, 500):
            with self.subTest(status=status):
                notify.reset_qq_cache()
                opener = FakeOpener(
                    [
                        token_response("tok"),
                        FakeResponse('{"message": "busy"}', status=status),
                    ]
                )
                res = notify.send_qq_bot(
                    self.qq_cfg(markdown=True, sanitize_urls=True),
                    "Title",
                    "Body",
                    opener=opener,
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["status"], status)
                self.assertEqual(len(opener.requests), 2)

    def test_qq_bot_markdown_fallback_sanitizes_urls(self):
        opener = FakeOpener(
            [
                token_response("tok"),
                FakeResponse(
                    json.dumps({"code": 40054008, "message": "markdown unsupported"}),
                    status=400,
                ),
                FakeResponse('{"code": 0}', status=200),
            ]
        )
        cfg = self.qq_cfg(markdown=True, sanitize_urls=True, scene="c2c", target="u1")
        res = notify.send_qq_bot(
            cfg, "Hi", "see https://example.com/x now", opener=opener
        )
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(opener.requests), 3)
        md_payload = request_json(opener.requests[1])
        self.assertEqual(md_payload["msg_type"], 2)
        self.assertIn("### Hi", md_payload["markdown"]["content"])
        plain_payload = request_json(opener.requests[2])
        self.assertEqual(plain_payload["msg_type"], 0)
        self.assertIn("https:\u200b//example.\u200bcom/x", plain_payload["content"])
        self.assertNotIn("https://example.com/x", plain_payload["content"])

    def test_qq_bot_markdown_fallback_failure_merges_errors(self):
        opener = FakeOpener(
            [
                token_response("tok"),
                FakeResponse(
                    json.dumps({"code": 40054008, "message": "md rejected"}),
                    status=400,
                ),
                FakeResponse(
                    json.dumps({"code": 40054008, "message": "plain rejected"}),
                    status=400,
                ),
            ]
        )
        res = notify.send_qq_bot(
            self.qq_cfg(markdown=True), "T", "B", opener=opener
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], 400)
        self.assertEqual(len(opener.requests), 3)
        self.assertIn("markdown:", res["error"])
        self.assertIn("plain:", res["error"])
        self.assertIn("md rejected", res["error"])
        self.assertIn("plain rejected", res["error"])

    def test_webhook_success_plain_text_and_empty_body(self):
        for body in ("OK", ""):
            with self.subTest(body=body):
                opener = FakeOpener(
                    [
                        FakeResponse(
                            body, status=200, headers={"Content-Type": "text/plain"}
                        )
                    ]
                )
                res = notify.send_webhook(
                    {"url": "https://hook.example/cb"},
                    "T",
                    "B",
                    {"type": "checkin"},
                    opener=opener,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["status"], 200)
                self.assertEqual(len(opener.requests), 1)

    def test_webhook_invalid_json_content_type_fails(self):
        opener = FakeOpener(
            [
                FakeResponse(
                    "not-json",
                    status=200,
                    headers={"Content-Type": "application/json; charset=utf-8"},
                )
            ]
        )
        res = notify.send_webhook(
            {"url": "https://hook.example/cb"}, "T", "B", {}, opener=opener
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], 200)
        self.assertEqual(res["error"], "invalid json response")

    def test_webhook_custom_headers_passthrough(self):
        opener = FakeOpener(
            [FakeResponse("OK", status=200, headers={"Content-Type": "text/plain"})]
        )
        cfg = {
            "url": "https://hook.example/cb",
            "headers": {"X-Custom": "abc", "Content-Type": "text/plain"},
        }
        res = notify.send_webhook(cfg, "T", "B", {"k": "v"}, opener=opener)
        self.assertTrue(res["ok"])
        headers = request_headers(opener.requests[0])
        self.assertEqual(headers.get("x-custom"), "abc")
        self.assertEqual(headers.get("content-type"), "text/plain")
        self.assertEqual(headers.get("user-agent"), notify.DEFAULT_USER_AGENT)
        self.assertEqual(
            request_json(opener.requests[0]),
            {"title": "T", "body": "B", "event": {"k": "v"}},
        )

    def test_webhook_custom_user_agent_preserved(self):
        opener = FakeOpener(
            [FakeResponse("OK", status=200, headers={"Content-Type": "text/plain"})]
        )
        cfg = {
            "url": "https://hook.example/cb",
            "headers": {"user-agent": "MyCustomUA/1.0"},
        }
        res = notify.send_webhook(cfg, "T", "B", {}, opener=opener)
        self.assertTrue(res["ok"])
        headers = request_headers(opener.requests[0])
        self.assertEqual(headers.get("user-agent"), "MyCustomUA/1.0")

    def test_webhook_invalid_protocol_rejected(self):
        opener = FakeOpener()
        for url in ("ftp://hook.example/cb", "file:///tmp/x", "", "not-a-url"):
            with self.subTest(url=url):
                res = notify.send_webhook({"url": url}, "T", "B", {}, opener=opener)
                self.assertFalse(res["ok"])
                self.assertEqual(res["error"], "invalid webhook URL")
        self.assertEqual(opener.requests, [])

    def test_dispatch_notifications_isolates_channel_failures(self):
        cfg = {
            "notify": {
                "tg_saved": {"enabled": True},
                "qqbot": {
                    "enabled": True,
                    "app_id": "a",
                    "app_secret": "s",
                    "scene": "c2c",
                    "target": "t",
                },
                "webhook": {"enabled": True, "url": "https://hook.example/cb"},
            }
        }

        def tg_sender(title, body):
            return {"ok": False, "error": "tg down"}

        with mock.patch(
            "tgq_cli.notify.send_qq_bot", side_effect=RuntimeError("qq boom")
        ) as m_qq, mock.patch(
            "tgq_cli.notify.send_webhook", return_value={"ok": True, "status": 200}
        ) as m_wh:
            results = notify.dispatch_notifications(
                cfg, "Title", "Body", {"type": "checkin"}, tg_sender=tg_sender
            )
        self.assertEqual(
            [item["channel"] for item in results], ["tg_saved", "qqbot", "webhook"]
        )
        self.assertFalse(results[0]["ok"])
        self.assertEqual(results[0]["error"], "tg down")
        self.assertFalse(results[1]["ok"])
        self.assertEqual(results[1]["error"], "qq boom")
        self.assertTrue(results[2]["ok"])
        self.assertEqual(m_qq.call_count, 1)
        self.assertEqual(m_wh.call_count, 1)

    def test_dispatch_only_filters_and_bypasses_enabled(self):
        cfg = {
            "notify": {
                "tg_saved": {"enabled": False},
                "qqbot": {
                    "enabled": False,
                    "app_id": "a",
                    "app_secret": "s",
                    "scene": "c2c",
                    "target": "t",
                },
                "webhook": {"enabled": False, "url": "https://hook.example/cb"},
            }
        }
        with mock.patch(
            "tgq_cli.notify.send_qq_bot", return_value={"ok": True, "status": 200}
        ) as m_qq, mock.patch("tgq_cli.notify.send_webhook") as m_wh:
            results = notify.dispatch_notifications(cfg, "T", "B", {}, only="qqbot")
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["channel"], "qqbot")
        self.assertTrue(results[0]["ok"])
        self.assertEqual(m_qq.call_count, 1)
        self.assertEqual(m_wh.call_count, 0)

        tg_calls = []

        def tg_sender(*args):
            tg_calls.append(args)
            return {"ok": True}

        with mock.patch("tgq_cli.notify.send_qq_bot") as m_qq2, mock.patch(
            "tgq_cli.notify.send_webhook"
        ) as m_wh2:
            results_tg = notify.dispatch_notifications(
                cfg, "T", "B", {}, tg_sender=tg_sender, only="tg"
            )
        self.assertEqual(results_tg, [{"channel": "tg_saved", "ok": True, "error": ""}])
        self.assertEqual(len(tg_calls), 1)
        m_qq2.assert_not_called()
        m_wh2.assert_not_called()

        unknown = notify.dispatch_notifications(cfg, "T", "B", {}, only="nope")
        self.assertEqual(
            unknown, [{"channel": "nope", "ok": False, "error": "unknown channel"}]
        )

    def test_direct_opener_ignores_proxy_env_and_disables_redirect(self):
        env = {
            "HTTP_PROXY": "http://127.0.0.1:9",
            "HTTPS_PROXY": "http://127.0.0.1:9",
            "ALL_PROXY": "http://127.0.0.1:9",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            default_opener = urllib.request.build_opener()
            opener = notify._direct_opener()
        self.assertTrue(
            any(
                isinstance(h, urllib.request.ProxyHandler) and h.proxies
                for h in default_opener.handlers
            )
        )
        proxy_handlers = [
            handler
            for handler in opener.handlers
            if isinstance(handler, urllib.request.ProxyHandler)
        ]
        for handler in proxy_handlers:
            self.assertEqual(handler.proxies, {})
        no_redirect = [
            handler
            for handler in opener.handlers
            if isinstance(handler, notify._NoRedirectHandler)
        ]
        self.assertTrue(no_redirect)
        req = urllib.request.Request("https://example.com/start")
        with self.assertRaises(urllib.error.HTTPError) as cm:
            no_redirect[0].redirect_request(
                req, None, 302, "Found", {}, "https://example.com/next"
            )
        self.assertEqual(cm.exception.code, 302)

        redirecting = notify._direct_opener(allow_redirect=True)
        self.assertFalse(
            any(
                isinstance(handler, notify._NoRedirectHandler)
                for handler in redirecting.handlers
            )
        )

    def test_webhook_rejects_userinfo_and_reset_bumps_gen(self):
        res = notify.send_webhook(
            {"url": "https://user:pass@example.com/hook"}, "T", "B", {}
        )
        self.assertFalse(res["ok"])
        before = notify._qq_gen
        notify.reset_qq_cache()
        self.assertGreater(notify._qq_gen, before)

    def test_http_200_read_error_fails_instead_of_empty_success(self):
        class FailingBodyResponse:
            status = 200
            headers = {"Content-Type": "text/plain"}

            def read(self, n=-1):
                raise TimeoutError("stream interrupted")

            def close(self):
                pass

        opener = FakeOpener([FailingBodyResponse()])
        res = notify.send_webhook({"url": "https://hook.example/cb"}, "T", "B", {}, opener=opener)
        self.assertFalse(res["ok"])
        self.assertIn("read failed", res["error"])

    def test_webhook_rejects_reserved_and_invalid_headers(self):
        opener = FakeOpener()
        for bad_headers in (
            {"Host": "evil.example"},
            {"Content-Length": "10"},
            {"X-Bad": "line1\r\nInjected: 1"},
            {"Bad Header": "val"},
            "{not-json",
        ):
            with self.subTest(bad_headers=bad_headers):
                res = notify.send_webhook(
                    {"url": "https://hook.example/cb", "headers": bad_headers},
                    "T",
                    "B",
                    {},
                    opener=opener,
                )
                self.assertFalse(res["ok"])
        self.assertEqual(opener.requests, [])

    def test_qq_bot_rejects_query_string_on_server(self):
        opener = FakeOpener()
        for bad_server in (
            "https://api.bot.qq.com?foo=bar",
            "https://api.bot.qq.com?",
            "https://api.bot.qq.com#frag",
        ):
            res = notify.send_qq_bot(
                self.qq_cfg(server=bad_server),
                "T",
                "B",
                opener=opener,
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "invalid HTTPS URL")
        self.assertEqual(opener.requests, [])

    def test_webhook_large_2xx_json_truncated_still_succeeds(self):
        big_json = '{"ok": true, "pad": "' + ("x" * (notify.MAX_HTTP_RESPONSE_BYTES + 1024)) + '"}'
        opener = FakeOpener(
            [FakeResponse(big_json, status=200, headers={"Content-Type": "application/json"})]
        )
        res = notify.send_webhook({"url": "https://hook.example/cb"}, "T", "B", {}, opener=opener)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], 200)


if __name__ == "__main__":
    unittest.main()
