"""Expose one connection per country and use Hiddify's native automatic selection.

For multiple visible nodes the client creates lowest and balance itself.
Custom balancers would appear alongside them and enter their candidate pools.
"""

from __future__ import annotations

import copy
import json
import re
import uuid


_AGENT = re.compile(r"^HiddifyNext/(\d+)\.(\d+)(?:\.(\d+))?(?:\b|$)", re.IGNORECASE)
_PASSTHROUGH = (("direct", "direct"), ("block", "block"), ("dns", "dns-out"))


def supported_client(agent: str) -> bool:
    match = _AGENT.match(agent or "")
    if not match:
        return False
    version = tuple(int(part or 0) for part in match.groups())
    return (4, 1, 0) <= version < (6, 0, 0)


COUNTRIES = {
    "de.gamelife.shop": "🇩🇪 Германия",
    "pl.gamelife.shop": "🇵🇱 Польша",
    "nl.gamelife.shop": "🇳🇱 Нидерланды",
    "kz.gamelife.shop": "🇰🇿 Казахстан",
    "us.gamelife.shop": "🇺🇸 США",
}

RELAY_COUNTRIES = frozenset({"kz.gamelife.shop", "us.gamelife.shop"})
RELAY_HOST = "de.gamelife.shop"
RELAY_TAG = "GameLife transit §hide§"


def curated_profile(profile):
    """Build a new client shell without bootstrapping unused endpoints."""
    outbounds = profile.get("outbounds")
    if not isinstance(outbounds, list):
        return None
    outbounds = [o for o in outbounds if isinstance(o, dict)]
    groups = [o for o in outbounds if o.get("type") == "urltest"]
    eligible = None
    if groups:
        eligible = {tag for group in groups if isinstance(group.get("outbounds"), list)
                    for tag in group["outbounds"] if isinstance(tag, str)}
    selected = {}
    for outbound in outbounds:
        host = outbound.get("server")
        if not isinstance(host, str) or host not in COUNTRIES or outbound.get("type") != "vless":
            continue
        tag = outbound.get("tag")
        if not isinstance(tag, str) or not tag or "§hide§" in tag or (eligible is not None and tag not in eligible):
            continue
        detour = outbound.get("detour")
        known_detour = (host in RELAY_COUNTRIES and detour == RELAY_TAG
                        and tag == COUNTRIES[host])
        if outbound.get("server_port") != 443 or (detour and not known_detour) or outbound.get("encryption") not in (None, "none"):
            continue
        tls, ws = outbound.get("tls"), outbound.get("transport")
        if not isinstance(tls, dict) or not isinstance(ws, dict):
            continue
        if tls.get("enabled") is not True or tls.get("server_name") != host or tls.get("insecure", False):
            continue
        path = ws.get("path")
        if ws.get("type") != "ws" or not isinstance(path, str) or not path.startswith("/") or len(path) > 2048:
            continue
        headers = ws.get("headers", {})
        if not isinstance(headers, dict) or not all(isinstance(key, str) for key in headers):
            continue
        hosts = [value for key, value in headers.items() if key.lower() == "host"]
        if any(value != host for value in hosts):
            continue
        try:
            uuid.UUID(outbound.get("uuid", ""))
        except (ValueError, TypeError, AttributeError):
            continue
        # The regular WS profile declares "none"; the HC variant omits it.
        # Prefer the regular one regardless of the order of the node response.
        if host not in selected or (outbound.get("encryption") == "none"
                                    and selected[host].get("encryption") is None):
            selected[host] = outbound
    if not selected:
        # A missing or untrusted node must never restore the unfiltered profile.
        # Preserve only the existing inactive-account block response.
        if len(outbounds) == 1 and outbounds[0].get("type") == "block" and not profile.get("endpoints"):
            return profile
        return None
    relay = RELAY_HOST in selected and any(host in selected for host in RELAY_COUNTRIES)
    proxies = []
    for host, label in COUNTRIES.items():
        if host in selected:
            item = copy.deepcopy(selected[host])
            item["tag"] = label
            # Older Hiddify releases reject even the explicit no-encryption value.
            item.pop("encryption", None)
            # A previously generated transit reference must not survive without
            # the German node it depends on.
            item.pop("detour", None)
            if relay and host in RELAY_COUNTRIES:
                item["detour"] = RELAY_TAG
            proxies.append(item)
    if relay:
        transit = copy.deepcopy(selected[RELAY_HOST])
        transit["tag"] = RELAY_TAG
        transit.pop("encryption", None)
        transit.pop("detour", None)
        proxies.append(transit)
    passthrough = [{"type": kind, "tag": tag} for kind, tag in _PASSTHROUGH
                   if any(o.get("type") == kind and o.get("tag") == tag for o in outbounds)]
    result = {"outbounds": [*proxies, *passthrough]}
    if "endpoints" in profile:
        result["endpoints"] = []
    return result


def automatic_profile(text: str, user_agent: str) -> str:
    """Filter supported Hiddify shells. Never fall back to unrelated endpoints."""
    if not supported_client(user_agent):
        return text
    try:
        profile = json.loads(text)
    except (TypeError, ValueError):
        return text
    blocked = {"outbounds": [{"type": "block", "tag": "block"}], "endpoints": []}
    if not isinstance(profile, dict) or set(profile) - {"outbounds", "endpoints"}:
        return json.dumps(blocked, ensure_ascii=False, separators=(",", ":"))
    curated = curated_profile(profile)
    if curated is None:
        curated = blocked
    if curated == profile:
        return text
    return json.dumps(curated, ensure_ascii=False, separators=(",", ":"))
