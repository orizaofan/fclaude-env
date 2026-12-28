"""Offline regressions for the proxy-only startup gate."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import preflight
from vless_to_xray import build_xray_config, configured_proxy, pin_proxy


class ProxyConfigTests(unittest.TestCase):
    def test_no_implicit_or_explicit_direct(self):
        for value in (None, "", "  ", "direct", " DIRECT ", "unknown://proxy.test",
                      "socks5://:1080", "socks5://proxy.test:0", "http://proxy.test:65536",
                      "ss://aes-128-gcm:@proxy.test:1080"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                build_xray_config(value)

    @patch.dict(os.environ, {}, clear=True)
    def test_missing_input_and_empty_override_are_fatal(self):
        with self.assertRaises(ValueError):
            configured_proxy({})
        profile = {"upstream": {"uri": "socks5://proxy.test:1080"}}
        self.assertEqual(configured_proxy(profile)["outbounds"][0]["protocol"], "socks")
        os.environ["FCLAUDE_UPSTREAM_URI"] = ""
        with self.assertRaises(ValueError):
            configured_proxy(profile)

    @patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("192.0.2.55", 443))])
    def test_pinned_peer_and_no_direct_outbound(self, resolver):
        config = build_xray_config("https://proxy.test:443")
        self.assertEqual(pin_proxy(config), ("192.0.2.55", 443))
        proxy, block = config["outbounds"]
        self.assertEqual(proxy["protocol"], "http")
        self.assertEqual(proxy["settings"]["servers"][0]["address"], "192.0.2.55")
        self.assertEqual(proxy["streamSettings"]["tlsSettings"]["serverName"], "proxy.test")
        self.assertEqual(block["protocol"], "blackhole")
        resolver.assert_called_once()

    def test_reject_local_peer(self):
        for address in ("127.0.0.1", "0.0.0.0", "169.254.1.1"):
            with self.subTest(address=address), self.assertRaises(ValueError):
                pin_proxy(build_xray_config("socks5://" + address + ":1080"))

    def test_ss2022_legacy_and_sip002_parsing(self):
        import base64
        legacy_payload = base64.urlsafe_b64encode(
            b"2022-blake3-aes-128-gcm:serverPSK==:userPSK==@ss.example.net:33262"
        ).decode().rstrip("=")
        cfg_legacy = build_xray_config(f"ss://{legacy_payload}#res")
        srv = cfg_legacy["outbounds"][0]["settings"]["servers"][0]
        self.assertEqual(cfg_legacy["outbounds"][0]["protocol"], "shadowsocks")
        self.assertEqual(srv["method"], "2022-blake3-aes-128-gcm")
        self.assertEqual(srv["password"], "serverPSK==:userPSK==")
        self.assertEqual(srv["address"], "ss.example.net")
        self.assertEqual(srv["port"], 33262)

        sip_userinfo = base64.urlsafe_b64encode(
            b"2022-blake3-aes-256-gcm:pskA==:pskB=="
        ).decode().rstrip("=")
        cfg_sip = build_xray_config(f"ss://{sip_userinfo}@sip.example.net:8388")
        srv2 = cfg_sip["outbounds"][0]["settings"]["servers"][0]
        self.assertEqual(srv2["method"], "2022-blake3-aes-256-gcm")
        self.assertEqual(srv2["password"], "pskA==:pskB==")
        self.assertEqual(srv2["port"], 8388)

    def test_vless_reality_and_ws_parsing(self):
        uri = (
            "vless://11111111-2222-3333-4444-555555555555@vless.example.net:443"
            "?encryption=none&flow=xtls-rprx-vision&security=reality&sni=www.microsoft.com"
            "&fp=chrome&pbk=PUBKEY123&sid=ab12&type=tcp#us"
        )
        cfg = build_xray_config(uri)
        ob = cfg["outbounds"][0]
        self.assertEqual(ob["protocol"], "vless")
        self.assertEqual(ob["settings"]["vnext"][0]["users"][0]["flow"], "xtls-rprx-vision")
        self.assertEqual(ob["streamSettings"]["security"], "reality")
        self.assertEqual(ob["streamSettings"]["realitySettings"]["publicKey"], "PUBKEY123")

        ws_uri = (
            "vless://11111111-2222-3333-4444-555555555555@ws.example.net:443"
            "?encryption=none&security=tls&sni=ws.example.net&type=ws&path=%2Fvless&host=ws.example.net"
        )
        cfg_ws = build_xray_config(ws_uri)
        self.assertEqual(cfg_ws["outbounds"][0]["streamSettings"]["wsSettings"]["path"], "/vless")

    @patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("198.51.100.88", 443))])
    def test_two_hop_transit_to_residential_chain(self, resolver):
        import base64
        ss_payload = base64.urlsafe_b64encode(
            b"2022-blake3-aes-128-gcm:srvPSK==:usrPSK==@hk.landing.example:33262"
        ).decode().rstrip("=")
        transit_uri = (
            "vless://11111111-2222-3333-4444-555555555555@transit.example.net:443"
            "?encryption=none&security=tls&sni=cft.example.net&type=xhttp&path=%2F456%2FHK"
        )
        cfg = build_xray_config(f"ss://{ss_payload}", transit_uri=transit_uri)
        self.assertEqual([o["tag"] for o in cfg["outbounds"]], ["proxy", "transit", "block"])
        self.assertEqual(cfg["outbounds"][0]["streamSettings"]["sockopt"]["dialerProxy"], "transit")
        pinned = pin_proxy(cfg)
        self.assertEqual(pinned, ("198.51.100.88", 443))
        # Transit hop is pinned to resolved IP; landing hop stays domain for remote dial via transit
        self.assertEqual(cfg["outbounds"][1]["settings"]["vnext"][0]["address"], "198.51.100.88")
        self.assertEqual(cfg["outbounds"][0]["settings"]["servers"][0]["address"], "hk.landing.example")
        resolver.assert_called_once()


class PreflightTests(unittest.TestCase):
    def check(self, strict, fail):
        with tempfile.TemporaryDirectory() as directory:
            profile = Path(directory) / "test.yaml"
            profile.write_text(f"region: {{strict_geo_check: {strict}, expected_country: EX}}")
            with patch.object(preflight, "PROFILE_PATH", str(profile)):
                if fail:
                    with self.assertRaises(SystemExit) as ctx:
                        preflight.main()
                    self.assertNotEqual(ctx.exception.code, 0)
                else:
                    preflight.main()

    @patch("preflight.fetch_geoip", side_effect=TimeoutError)
    def test_outage_fatal_even_with_optional_region(self, fetch):
        for strict in (True, False):
            self.check(strict, True)

    @patch("preflight.fetch_geoip", return_value={"country": "XX", "ip": "192.0.2.55"})
    def test_only_region_mismatch_is_optional(self, fetch):
        self.check(True, True)
        self.check(False, False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
