import asyncio
import ipaddress
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from server import live_gateway as gw_mod


def fake_request(remote="203.0.113.9", token="secret-token", path="/health", xff=None):
    headers = {}
    if token is not None:
        headers["X-Gateway-Token"] = token
    if xff is not None:
        headers["X-Forwarded-For"] = xff
    return SimpleNamespace(remote=remote, headers=headers, path=path, content_length=0)


class GatewayAuthTest(unittest.TestCase):
    def setUp(self):
        self.gw = gw_mod.Gateway()

    def check(self, request, **kwargs):
        defaults = {"TOKEN": "secret-token", "ALLOW_NETS": [], "TRUST_PROXY": False}
        defaults.update(kwargs)
        with patch.multiple(gw_mod, **defaults):
            return asyncio.run(self.gw.check_auth(request))

    def test_direct_http_valid_token_from_any_ip(self):
        self.assertIsNone(self.check(fake_request(remote="203.0.113.9")))
        self.assertIsNone(self.check(fake_request(remote="10.0.0.8")))

    def test_wrong_or_missing_token(self):
        for token in (None, "", "wrong"):
            resp = self.check(fake_request(token=token))
            self.assertEqual(resp.status, 403)
            self.assertIn("invalid token", resp.text)

    def test_ip_allowlist(self):
        nets = [ipaddress.ip_network("198.51.100.0/24")]
        self.assertIsNone(self.check(fake_request(remote="198.51.100.7"), ALLOW_NETS=nets))
        resp = self.check(fake_request(remote="203.0.113.9"), ALLOW_NETS=nets)
        self.assertEqual(resp.status, 403)
        self.assertIn("client ip not allowed", resp.text)

    def test_trust_proxy_uses_xff_only_when_enabled(self):
        nets = [ipaddress.ip_network("198.51.100.0/24")]
        req = fake_request(remote="127.0.0.1", xff="198.51.100.7, 10.0.0.1")
        self.assertEqual(self.check(req, ALLOW_NETS=nets).status, 403)
        self.assertIsNone(self.check(req, ALLOW_NETS=nets, TRUST_PROXY=True))

    def test_extra_ports_parsing(self):
        with patch.dict("os.environ", {"LIVE_GATEWAY_EXTRA_PORTS": "18020, 18021 bad"}):
            self.assertEqual(gw_mod._extra_ports(), [18020, 18021])

    def test_oversized_body_rejected(self):
        req = fake_request()
        req.content_length = gw_mod.MAX_BODY + 1
        resp = self.check(req)
        self.assertEqual(resp.status, 413)


if __name__ == "__main__":
    unittest.main()
