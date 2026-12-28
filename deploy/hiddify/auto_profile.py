"""Expose individual VPN nodes and an automatic latency-based group in Hiddify.

Hiddify rebuilds profiles and ignores the panel's selector and URL-test group.
Its core keeps balancers, so Auto provides a latency-based option while the
original node tags remain selectable. The old alias preserves saved selections.
"""

from __future__ import annotations

import copy
import json
import re
import uuid


AUTO_TAG = "Auto"
AUTO_ALIAS_TAG = "Auto (backup)"
_AGENT = re.compile(r"^HiddifyNext/(\d+)\.(\d+)(?:\.(\d+))?(?:\b|$)", re.IGNORECASE)
_PASSTHROUGH = {("direct", "direct"), ("block", "block"), ("dns", "dns-out")}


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


def curated_profile(profile):
    """Keep only verified WS/TLS VLESS candidates on owned country domains."""
    outbounds = profile.get("outbounds")
    if not isinstance(outbounds, list) or not all(isinstance(o, dict) for o in outbounds):
        return None
    selected = {}
    for outbound in outbounds:
        host = outbound.get("server")
        if not isinstance(host, str) or host not in COUNTRIES or host in selected or outbound.get("type") != "vless":
            continue
        if outbound.get("server_port") != 443 or outbound.get("detour") or outbound.get("encryption") not in (None, "none"):
            continue
        tls, ws = outbound.get("tls"), outbound.get("transport")
        if not isinstance(tls, dict) or not isinstance(ws, dict):
            continue
        if tls.get("enabled") is not True or tls.get("server_name") != host or tls.get("insecure", False):
            continue
        if ws.get("type") != "ws":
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
        item = copy.deepcopy(outbound)
        item["tag"] = COUNTRIES[host]
        item.pop("encryption", None)
        selected[host] = item
    if not selected:
        # A missing or untrusted node must never restore the unfiltered profile.
        # Preserve only the existing inactive-account block response.
        if len(outbounds) == 1 and outbounds[0].get("type") == "block" and not profile.get("endpoints"):
            return profile
        return {"outbounds": [{"type": "block", "tag": "block"}], "endpoints": []}
    members = [COUNTRIES[host] for host in COUNTRIES if host in selected]
    auto = {"type": "balancer", "tag": AUTO_TAG, "strategy": "lowest-delay", "outbounds": members,
            "tolerance": 20, "delay_acceptable_ratio": 2, "interrupt_exist_connections": True}
    alias = {"type": "balancer", "tag": AUTO_ALIAS_TAG, "strategy": "lowest-delay", "outbounds": [AUTO_TAG],
             "tolerance": 20, "delay_acceptable_ratio": 2, "interrupt_exist_connections": True}
    passthrough = [{"type": kind, "tag": tag} for kind, tag in (("direct", "direct"), ("block", "block"), ("dns", "dns-out"))
                   if any(o.get("type") == kind and o.get("tag") == tag for o in outbounds)]
    result = {"outbounds": [auto, alias, *[selected[h] for h in COUNTRIES if h in selected], *passthrough]}
    if "endpoints" in profile:
        result["endpoints"] = []
    return result

def automatic_profile(text: str, user_agent: str) -> str:
    """Return a safe automatic profile or the original for unsupported inputs.

    Expired users, other applications, unusual configs and unsupported app
    versions retain the panel's original response. Never introduce a direct
    outbound into the automatic group's members.
    """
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
