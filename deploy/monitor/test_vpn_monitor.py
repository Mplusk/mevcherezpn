import contextlib
import copy
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import vpn_monitor as monitor


def profiles():
    return {name: {"tag": name, "protocol": "vless",
                   "settings": {"vnext": [{"address": host, "port": 443, "users": [{"id": "test-only"}]}]},
                   "streamSettings": {"network": "ws", "security": "tls", "tlsSettings": {"serverName": host},
                                      "wsSettings": {"host": host, "path": "/test"}}}
            for name, (host, _) in monitor.NODES.items()}


class MonitorTests(unittest.TestCase):
    def test_subscription_extracts_current_nodes_and_deduplicates_labels(self):
        expected = profiles()
        duplicate = [dict(copy.deepcopy(item), tag="other") for item in expected.values()]
        result = monitor.subscription_profiles([{"outbounds": list(expected.values())}, {"outbounds": duplicate}])
        self.assertEqual(result, expected)
        self.assertEqual(set(result), {"de", "pl", "nl", "kz", "us"})

    def test_us_websocket_paths_are_both_available_but_other_differences_are_rejected(self):
        expected = profiles()
        other = copy.deepcopy(expected["us"])
        other["streamSettings"]["wsSettings"]["path"] = "/alternative"
        result = monitor.subscription_profiles({"outbounds": list(expected.values()) + [other]})
        self.assertEqual(result["us"], [expected["us"], other])
        other["settings"]["vnext"][0]["users"][0]["id"] = "other-user"
        result = monitor.subscription_profiles({"outbounds": list(expected.values()) + [other]})
        self.assertNotIn("us", result)

    def test_conflicting_or_unsafe_profiles_are_not_selected(self):
        good = profiles()
        duplicate = copy.deepcopy(good["nl"])
        duplicate["streamSettings"]["wsSettings"]["path"] = "/different"
        result = monitor.subscription_profiles({"outbounds": list(good.values()) + [duplicate]})
        self.assertNotIn("nl", result)
        self.assertIn("de", result)
        for mutate in (lambda p: p["settings"]["vnext"][0].update(address="evil.example"),
                       lambda p: p["streamSettings"]["tlsSettings"].update(allowInsecure=True),
                       lambda p: p["streamSettings"]["wsSettings"].update(host="evil.example"),
                       lambda p: p.update(proxySettings={"tag": "other"})):
            candidate = copy.deepcopy(good["de"])
            mutate(candidate)
            self.assertFalse(monitor.valid_outbound(candidate, monitor.NODES["de"][0]))

    def test_old_fallback_does_not_silently_mark_new_nodes_healthy(self):
        data = profiles()
        del data["kz"]
        del data["us"]
        data["nl"]["settings"]["vnext"][0]["address"] = "nl1.gamelife.shop"
        self.assertEqual(set(monitor.fallback_profiles(json.dumps(data))), {"de", "pl"})
        self.assertEqual(monitor.fallback_profiles("not-json"), {})

    def test_url_allowlist_and_redirect_block(self):
        self.assertTrue(monitor.validate_subscription_url("https://nl.gamelife.shop/example/xray/"))
        for url in ("http://nl.gamelife.shop/xray/", "https://evil.example/xray/",
                    "https://user@nl.gamelife.shop/xray/", "https://nl.gamelife.shop:444/xray/"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                monitor.validate_subscription_url(url)
        self.assertIsNone(monitor.NoRedirect().redirect_request(None, None, 302, "", {}, "https://evil.example"))

    @patch("vpn_monitor.urllib.request.build_opener")
    def test_subscription_response_validation(self, build_opener):
        response = Mock()
        response.status = 200
        response.read.return_value = json.dumps({"outbounds": list(profiles().values())}).encode()
        build_opener.return_value.open.return_value.__enter__ = Mock(return_value=response)
        build_opener.return_value.open.return_value.__exit__ = Mock(return_value=False)
        self.assertEqual(set(monitor.fetch_subscription_profiles("https://gamelife.shop/test/xray/")), set(monitor.NODES))
        response.read.return_value = b"x" * (1024 * 1024 + 1)
        with self.assertRaises(ValueError):
            monitor.fetch_subscription_profiles("https://gamelife.shop/test/xray/")

    @patch("vpn_monitor.time.sleep")
    @patch("vpn_monitor.subprocess.run")
    @patch("vpn_monitor.subprocess.Popen")
    def test_probe_checks_exit_and_does_not_pass_secrets_to_child(self, popen, run, _):
        process = Mock()
        process.stdin = io.BytesIO()
        process.poll.return_value = None
        popen.return_value = process
        run.return_value = Mock(returncode=0, stdout=b"201.58.134.90\n")
        with patch.dict(os.environ, {"MONITOR_PROFILE_JSON": "private", "MONITOR_SUBSCRIPTION_URL": "private",
                                     "MONITOR_SMTP_PASSWORD": "private"}):
            self.assertTrue(monitor.probe_one("xray", profiles()["de"], "201.58.134.90"))
        self.assertNotIn("MONITOR_PROFILE_JSON", popen.call_args.kwargs["env"])
        self.assertNotIn("MONITOR_SUBSCRIPTION_URL", run.call_args.kwargs["env"])
        self.assertNotIn("MONITOR_SMTP_PASSWORD", popen.call_args.kwargs["env"])
        run.return_value.stdout = b"203.0.113.9"
        process.stdin = io.BytesIO()
        self.assertFalse(monitor.probe_one("xray", profiles()["de"], "201.58.134.90"))

    @patch("vpn_monitor.retry", return_value=True)
    @patch("vpn_monitor.fetch_subscription_profiles", side_effect=lambda _: profiles())
    def test_main_uses_current_subscription_instead_of_stale_secret(self, fetch, probe):
        with tempfile.TemporaryDirectory() as directory:
            result = Path(directory) / "result.json"
            with patch.dict(os.environ, {"MONITOR_PROFILE_JSON": "stale-secret",
                                         "MONITOR_SUBSCRIPTION_URL": "https://gamelife.shop/test/xray/",
                                         "MONITOR_RESULT_FILE": str(result)}, clear=True):
                self.assertEqual(monitor.main(), 0)
            self.assertEqual(json.loads(result.read_text()), dict.fromkeys((*monitor.NODES, "subscription"), "ok"))
        self.assertEqual(probe.call_count, 5)

    @patch("vpn_monitor.retry", side_effect=[True, False, True, True, True])
    @patch("vpn_monitor.fetch_subscription_profiles", side_effect=lambda _: profiles())
    def test_failed_node_does_not_hide_other_nodes_or_subscription(self, fetch, probe):
        with tempfile.TemporaryDirectory() as directory:
            result = Path(directory) / "result.json"
            with patch.dict(os.environ, {"MONITOR_SUBSCRIPTION_URL": "https://gamelife.shop/test/xray/",
                                         "MONITOR_RESULT_FILE": str(result)}, clear=True):
                self.assertEqual(monitor.main(), 1)
            states = json.loads(result.read_text())
        self.assertEqual(states, {"de": "ok", "pl": "failed", "nl": "ok", "kz": "ok", "us": "ok", "subscription": "ok"})
        self.assertEqual(probe.call_count, 5)

    @patch("vpn_monitor.retry", return_value=True)
    @patch("vpn_monitor.fetch_subscription_profiles", side_effect=lambda _: {k: v for k, v in profiles().items() if k != "kz"})
    def test_missing_node_is_not_reported_as_working(self, fetch, probe):
        with tempfile.TemporaryDirectory() as directory:
            result = Path(directory) / "result.json"
            with patch.dict(os.environ, {"MONITOR_SUBSCRIPTION_URL": "https://gamelife.shop/test/xray/",
                                         "MONITOR_RESULT_FILE": str(result)}, clear=True):
                self.assertEqual(monitor.main(), 1)
            states = json.loads(result.read_text())
        self.assertEqual(states["kz"], "configuration_error")
        self.assertEqual(states["subscription"], "failed")
        self.assertEqual(probe.call_count, 4)

    @patch("vpn_monitor.time.sleep")
    @patch("vpn_monitor.retry", return_value=True)
    @patch("vpn_monitor.fetch_subscription_profiles", side_effect=OSError("private-error"))
    def test_failed_subscription_still_checks_safe_fallbacks_without_leaking(self, fetch, probe, _):
        fallback = profiles()
        del fallback["kz"]
        del fallback["us"]
        fallback["nl"]["settings"]["vnext"][0]["address"] = "nl1.gamelife.shop"
        with tempfile.TemporaryDirectory() as directory:
            result = Path(directory) / "result.json"
            output = io.StringIO()
            with patch.dict(os.environ, {"MONITOR_PROFILE_JSON": json.dumps(fallback),
                                         "MONITOR_SUBSCRIPTION_URL": "https://gamelife.shop/test/xray/",
                                         "MONITOR_RESULT_FILE": str(result)}, clear=True), contextlib.redirect_stdout(output):
                self.assertEqual(monitor.main(), 1)
            states = json.loads(result.read_text())
        self.assertEqual(states, {"de": "ok", "pl": "ok", "nl": "configuration_error",
                                  "kz": "configuration_error", "us": "configuration_error", "subscription": "failed"})
        self.assertEqual(probe.call_count, 2)
        self.assertNotIn("private-error", output.getvalue())
        self.assertNotIn("test-only", output.getvalue())

    @patch("vpn_monitor.retry", side_effect=lambda func: func())
    @patch("vpn_monitor.probe_one", side_effect=[True, True, True, True, False, True])
    def test_us_tries_second_valid_path_if_first_fails(self, probe, retry):
        current = profiles()
        alternate = copy.deepcopy(current["us"])
        alternate["streamSettings"]["wsSettings"]["path"] = "/alternative"
        current["us"] = [current["us"], alternate]
        with tempfile.TemporaryDirectory() as directory:
            result = Path(directory) / "result.json"
            with patch("vpn_monitor.fetch_subscription_profiles", return_value=current), patch.dict(
                    os.environ, {"MONITOR_SUBSCRIPTION_URL": "https://gamelife.shop/test/xray/",
                                 "MONITOR_RESULT_FILE": str(result)}, clear=True):
                self.assertEqual(monitor.main(), 0)
            self.assertEqual(json.loads(result.read_text())["us"], "ok")
        self.assertEqual(probe.call_count, 6)


if __name__ == "__main__":
    unittest.main()
