import asyncio
import contextlib
import io
import json
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

from aiohttp import web

from server import live_gateway as gw_mod
from server.live_gateway import access_log_middleware


class AccessLogTest(unittest.TestCase):
    def setUp(self):
        async def echo(request):
            body = await request.json()
            return web.json_response({"code": 0, "msg": "ok", "data": body})

        self.app = web.Application()
        self.app.middlewares.append(access_log_middleware)
        self.app.router.add_post("/v1/shops", echo)

    def request(self, payload, token="secret"):
        async def run():
            runner = web.AppRunner(self.app)
            await runner.setup()
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            port = site._server.sockets[0].getsockname()[1]
            def do_http():
                headers = {"Content-Type": "application/json"}
                if token is not None:
                    headers["X-Gateway-Token"] = token
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/shops",
                    data=json.dumps(payload).encode("utf-8"), headers=headers,
                )
                try:
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        return json.load(resp)
                except urllib.error.HTTPError as exc:
                    return json.load(exc)

            try:
                return await asyncio.to_thread(do_http)
            finally:
                await runner.cleanup()

        buf = io.StringIO()
        with patch.object(gw_mod, "TOKEN", "secret"), patch.object(gw_mod, "ACCESS_LOG", True):
            with contextlib.redirect_stdout(buf):
                result = asyncio.run(run())
        return result, buf.getvalue()

    def test_json_body_preserved_and_log_redacted(self):
        payload = {
            "action": "start", "shop_id": "shop_b", "request_id": "r1", "sku_id": "SKU-02",
            "text": "SECRET_SPEECH_CONTENT",
            "callback_token": "SECRET_CALLBACK",
            "stream_config": {"credential": {"push_key": "SECRET_PUSH_KEY"}},
        }
        result, line = self.request(payload)
        self.assertEqual(result["data"], payload)
        self.assertIn("token=ok", line)
        self.assertIn("action=start", line)
        self.assertIn("shop_id=shop_b", line)
        self.assertIn("request_id=r1", line)
        for secret in ("SECRET_SPEECH_CONTENT", "SECRET_CALLBACK", "SECRET_PUSH_KEY", "secret"):
            self.assertNotIn(secret, line)

    def test_bad_token_logged(self):
        result, line = self.request({"action": "list"}, token="wrong")
        self.assertIn("token=bad", line)


if __name__ == "__main__":
    unittest.main()
