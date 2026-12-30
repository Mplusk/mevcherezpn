import json
import unittest
from unittest.mock import patch

from auto_profile import COUNTRIES, RELAY_TAG, automatic_profile, supported_client
from install_auto_profile import HEADERS_NEW, HEADERS_OLD, NEW, OLD, transform_source


AGENT = "HiddifyNext/5.9.15 (android) like ClashMeta v2ray sing-box"


def fixture():
    return {"outbounds": [
        {"type": "selector", "tag": "Select", "default": "Auto",
         "outbounds": ["Auto", "NL", "DE", "PL"]},
        {"type": "urltest", "tag": "Auto", "outbounds": ["NL", "DE", "PL"]},
        *[{"type": "vless", "tag": name, "server": name.lower() + ".example",
           "server_port": 443, "uuid": "00000000-0000-4000-8000-000000000001",
           "tls": {"enabled": True, "server_name": name.lower() + ".example"},
           "transport": {"type": "ws", "path": "/ws", "headers": {"Host": name.lower() + ".example"}}}
          for name in ("NL", "DE", "PL")],
        {"type": "direct", "tag": "direct"},
        {"type": "block", "tag": "block"},
        {"type": "dns", "tag": "dns-out"},
    ]}


COUNTRY_FIXTURE = {"nl.example": "NL", "de.example": "DE", "pl.example": "PL"}


@patch.dict("auto_profile.COUNTRIES", COUNTRY_FIXTURE, clear=True)
class AutomaticProfileTests(unittest.TestCase):
    def test_supported_clients_only(self):
        for agent in ("HiddifyNext/4.1.1 (windows)", AGENT, "hiddifynext/5.9.15"):
            self.assertTrue(supported_client(agent), agent)
        for agent in ("HiddifyNext/4.0.9", "HiddifyNext/6.0.0", "HiddifyNext",
                      "sing-box/1.13", "Dart/3", "Mozilla/5.0"):
            self.assertFalse(supported_client(agent), agent)

    def test_native_selection_receives_manual_nodes_and_preserves_credentials(self):
        original = fixture()
        result = json.loads(automatic_profile(json.dumps(original), AGENT))
        self.assertEqual([o["type"] for o in result["outbounds"]],
                         ["vless", "vless", "vless", "direct", "block", "dns"])
        proxies = [out for out in result["outbounds"] if out["type"] == "vless"]
        self.assertEqual(len(proxies), 3)
        self.assertEqual([out["tag"] for out in proxies], ["NL", "DE", "PL"])
        self.assertTrue(all("§hide§" not in out["tag"] for out in proxies))
        for before, after in zip(original["outbounds"][2:5], proxies):
            self.assertEqual({k: v for k, v in after.items() if k != "tag"},
                             {k: v for k, v in before.items() if k != "tag"})
        self.assertEqual(original, fixture())

    def test_explicit_no_encryption_is_compatible_with_older_clients(self):
        data = fixture()
        for proxy in data["outbounds"][2:5]:
            proxy["encryption"] = "none"
        result = json.loads(automatic_profile(json.dumps(data), AGENT))
        proxies = [out for out in result["outbounds"] if out["type"] == "vless"]
        self.assertEqual(len(proxies), 3)
        self.assertTrue(all("encryption" not in out for out in proxies))

    def test_no_groups_or_aliases_survive_reimport(self):
        data = fixture()
        data["outbounds"][:2] = [
            {"type": "balancer", "tag": "Auto", "outbounds": ["NL", "DE", "PL"]},
            {"type": "balancer", "tag": "Auto (backup)", "outbounds": ["Auto"]},
        ]
        for agent in (AGENT, "HiddifyNext/4.1.1 (macos)"):
            result = json.loads(automatic_profile(json.dumps(data), agent))
            self.assertEqual(result["outbounds"], fixture()["outbounds"][2:])

    def test_single_working_node_has_no_redundant_group(self):
        data = fixture()
        data["outbounds"][1]["outbounds"] = ["NL"]
        data["outbounds"] = [x for x in data["outbounds"] if x.get("tag") not in ("DE", "PL")]
        result = json.loads(automatic_profile(json.dumps(data), AGENT))
        self.assertEqual([o["tag"] for o in result["outbounds"]], ["NL", "direct", "block", "dns-out"])

    def test_other_app_and_inactive_account_are_unchanged(self):
        source = json.dumps(fixture())
        self.assertEqual(automatic_profile(source, "sing-box/1.13"), source)
        inactive = json.dumps({"outbounds": [{"type": "block", "tag": "expired"}]})
        self.assertEqual(automatic_profile(inactive, AGENT), inactive)
        self.assertEqual(automatic_profile("not json", AGENT), "not json")

    def test_rejected_nodes_are_not_placed_in_auto_group(self):
        data = fixture()
        data["outbounds"][2]["detour"] = "direct"
        data["outbounds"][3]["tls"]["insecure"] = True
        result = json.loads(automatic_profile(json.dumps(data), AGENT))
        self.assertEqual([o["tag"] for o in result["outbounds"] if o["type"] == "vless"], ["PL"])

    def test_output_is_deterministic_and_idempotent(self):
        data = json.dumps(fixture(), ensure_ascii=False)
        result = automatic_profile(data, AGENT)
        self.assertEqual(automatic_profile(data, AGENT), result)
        self.assertEqual(automatic_profile(result, AGENT), result)


class CountryDeduplicationTests(unittest.TestCase):
    def candidate(self, host):
        return {"type": "vless", "tag": "old " + host, "server": host, "server_port": 443,
                "uuid": "00000000-0000-4000-8000-000000000001", "encryption": "none",
                "tls": {"enabled": True, "server_name": host},
                "transport": {"type": "ws", "path": "/ws", "headers": {"Host": host}}}

    def test_only_one_vless_ws_tls_per_owned_country_and_no_endpoints(self):
        nodes = [self.candidate(host) for host in COUNTRIES]
        duplicate = self.candidate("us.gamelife.shop"); duplicate["transport"]["path"] = "/second"
        profile = {"outbounds": [{"type": "selector", "tag": "Select"}, {"type": "vmess", "tag": "noise"},
                                 *nodes, duplicate, {"type": "direct", "tag": "direct"}],
                   "endpoints": [{"type": "wireguard", "tag": "bad", "server": "31.77.41.151.sslip.io"}]}
        for agent in ("HiddifyNext/4.1.1 (macos)", "HiddifyNext/5.9.15 (android)"):
            result = json.loads(automatic_profile(json.dumps(profile), agent))
            chosen = [o for o in result["outbounds"] if o["type"] == "vless" and o["tag"] != RELAY_TAG]
            self.assertEqual(len(chosen), 5)
            self.assertEqual([o["tag"] for o in chosen], list(COUNTRIES.values()))
            self.assertEqual(result["endpoints"], [])
            self.assertEqual([o["type"] for o in result["outbounds"]], ["vless"] * 6 + ["direct"])
            by_host = {o["server"]: o for o in chosen}
            for host in ("kz.gamelife.shop", "us.gamelife.shop"):
                self.assertEqual(by_host[host]["detour"], RELAY_TAG)
            transit = [o for o in result["outbounds"] if o["tag"] == RELAY_TAG]
            self.assertEqual(len(transit), 1)
            self.assertEqual(transit[0]["server"], "de.gamelife.shop")
            self.assertNotIn("detour", transit[0])
            self.assertEqual(json.loads(automatic_profile(json.dumps(result), agent)), result)
            self.assertTrue(all("encryption" not in o for o in chosen))
            self.assertNotIn("sslip.io", json.dumps(result))

    def test_missing_germany_removes_unusable_transit_reference(self):
        de = self.candidate("de.gamelife.shop")
        kz = self.candidate("kz.gamelife.shop")
        output = json.loads(automatic_profile(json.dumps({"outbounds": [de, kz]}), AGENT))
        kz = next(o for o in output["outbounds"] if o["server"] == "kz.gamelife.shop")
        self.assertEqual(kz["detour"], RELAY_TAG)
        alone = json.loads(automatic_profile(json.dumps({"outbounds": [kz]}), AGENT))
        self.assertEqual(len(alone["outbounds"]), 1)
        self.assertNotIn("detour", alone["outbounds"][0])

    def test_rejects_insecure_untrusted_or_bad_transport_candidates(self):
        valid = self.candidate("de.gamelife.shop")
        variants = []
        node = self.candidate("us.gamelife.shop"); node["tls"]["insecure"] = True; variants.append(node)
        node = self.candidate("pl.gamelife.shop"); node["tls"]["server_name"] = "evil.example"; variants.append(node)
        node = self.candidate("nl.gamelife.shop"); node["transport"]["headers"]["Host"] = "evil.example"; variants.append(node)
        node = self.candidate("kz.gamelife.shop"); node["detour"] = "direct"; variants.append(node)
        node = self.candidate("us.gamelife.shop"); node["server_port"] = 80; variants.append(node)
        node = self.candidate("us.gamelife.shop"); node["transport"]["type"] = "tcp"; variants.append(node)
        node = self.candidate("us.gamelife.shop"); node["uuid"] = "wrong"; variants.append(node)
        result = json.loads(automatic_profile(json.dumps({"outbounds": [valid, *variants]}), AGENT))
        self.assertEqual([o["tag"] for o in result["outbounds"]], [COUNTRIES["de.gamelife.shop"]])
        self.assertEqual(sum(o["type"] == "vless" for o in result["outbounds"]), 1)

    def test_regular_ws_wins_even_if_hc_is_first_and_unlisted_nodes_stay_hidden(self):
        plain = self.candidate("us.gamelife.shop")
        other = self.candidate("us.gamelife.shop")
        other.pop("encryption")
        other["transport"]["path"] = "/alternative"
        other["tag"] = "hc"
        group = {"type": "urltest", "tag": "Auto", "outbounds": [plain["tag"], "hc"]}
        for pair in ([other, plain], [plain, other]):
            raw = {"outbounds": [group, *pair, self.candidate("de.gamelife.shop")]}
            result = json.loads(automatic_profile(json.dumps(raw), AGENT))
            self.assertEqual([o["tag"] for o in result["outbounds"]], [COUNTRIES["us.gamelife.shop"]])
            self.assertEqual(result["outbounds"][0]["transport"]["path"], "/ws")

    def test_empty_or_untrusted_set_is_blocked_without_wireguard(self):
        bad = self.candidate("us.gamelife.shop")
        bad["tls"]["insecure"] = True
        raw = json.dumps({"outbounds": [bad], "endpoints": [{"type": "wireguard", "tag": "bad"}]})
        result = json.loads(automatic_profile(raw, AGENT))
        self.assertEqual(result, {"outbounds": [{"type": "block", "tag": "block"}], "endpoints": []})

    def test_malformed_and_unknown_profile_does_not_restore_unfiltered_endpoints(self):
        for profile in ({"outbounds": "invalid", "endpoints": [{"type": "wireguard"}]},
                        {"outbounds": [], "endpoints": [{"type": "wireguard"}], "route": {"final": "direct"}}):
            result = json.loads(automatic_profile(json.dumps(profile), AGENT))
            self.assertEqual(result, {"outbounds": [{"type": "block", "tag": "block"}], "endpoints": []})

    def test_unsupported_app_is_unchanged(self):
        raw = json.dumps({"outbounds": [self.candidate("de.gamelife.shop")], "endpoints": [{"type": "wireguard"}]})
        self.assertEqual(automatic_profile(raw, "sing-box/1.13"), raw)


class InstallerTests(unittest.TestCase):
    def test_exact_hook_and_idempotence(self):
        source = "def handler(self, core, c):\n" + OLD + "\ndef add_headers(c):\n" + HEADERS_OLD
        updated = transform_source(source)
        self.assertIn(NEW, updated)
        self.assertIn(HEADERS_NEW, updated)
        self.assertEqual(transform_source(updated), updated)

    def test_unknown_or_partial_source_is_rejected(self):
        with self.assertRaises(ValueError):
            transform_source("def handler():\n    pass\n")
        with self.assertRaises(ValueError):
            transform_source("def handler(self, core, c):\n" + NEW + OLD)


if __name__ == "__main__":
    unittest.main()
