"""External VPN probes. Never print credentials, URLs, client output or responses."""
import copy
import ipaddress
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

NODES = {
    "de": ("de.gamelife.shop", "201.58.134.90"),
    "pl": ("pl.gamelife.shop", "191.217.211.240"),
    "nl": ("nl.gamelife.shop", "88.214.54.105"),
    "kz": ("kz.gamelife.shop", "5.180.27.111"),
    "us": ("us.gamelife.shop", "31.77.41.151"),
}
SUBSCRIPTION_HOSTS = {"gamelife.shop", "de.gamelife.shop", "pl.gamelife.shop", "nl1.gamelife.shop", "nl.gamelife.shop", "kz.gamelife.shop", "us.gamelife.shop"}
IP_CHECK_URLS = ("https://api.ipify.org/", "https://icanhazip.com/")


def valid_outbound(out, hostname):
    """Only use the expected direct VLESS/WS/TLS endpoint from a subscription."""
    if not isinstance(out, dict) or out.get("protocol") != "vless" or out.get("proxySettings"):
        return False
    targets = out.get("settings", {}).get("vnext", [])
    stream = out.get("streamSettings", {})
    tls = stream.get("tlsSettings", {})
    ws = stream.get("wsSettings", {})
    headers = ws.get("headers", {})
    if not isinstance(headers, dict):
        return False
    hosts = [value for key, value in headers.items() if key.lower() == "host"]
    if ws.get("host"):
        hosts.append(ws["host"])
    return (len(targets) == 1 and targets[0].get("address") == hostname
            and targets[0].get("port") == 443 and bool(targets[0].get("users"))
            and stream.get("network") in ("ws", "websocket") and stream.get("security") == "tls"
            and tls.get("serverName") == hostname and not tls.get("allowInsecure", False)
            and not stream.get("sockopt", {}).get("dialerProxy")
            and all(host == hostname for host in hosts))


def equivalent_ws_paths(outbounds):
    """Accept a bounded set that differs only by the WebSocket path."""
    if not 2 <= len(outbounds) <= 8:
        return False
    normalized = []
    for outbound in outbounds:
        candidate = copy.deepcopy(outbound)
        candidate.pop("tag", None)
        try:
            path = candidate["streamSettings"]["wsSettings"].pop("path")
        except (KeyError, TypeError, AttributeError):
            return False
        if not isinstance(path, str) or not path.startswith("/") or len(path) > 2048:
            return False
        normalized.append(candidate)
    return all(item == normalized[0] for item in normalized[1:])


def subscription_profiles(data):
    """Extract unique current node profiles without exposing subscription data."""
    configs = data if isinstance(data, list) else [data]
    if not configs or not all(isinstance(config, dict) for config in configs):
        raise ValueError("invalid subscription content")
    candidates = {name: [] for name in NODES}
    for config in configs:
        outbounds = config.get("outbounds", [])
        if not isinstance(outbounds, list):
            raise ValueError("invalid subscription outbounds")
        for outbound in outbounds:
            for name, (hostname, _) in NODES.items():
                try:
                    if valid_outbound(outbound, hostname):
                        # Duplicate configurations with different labels are equivalent.
                        comparable = dict(outbound)
                        comparable.pop("tag", None)
                        if not any(existing[0] == comparable for existing in candidates[name]):
                            candidates[name].append((comparable, outbound))
                except (AttributeError, TypeError):
                    continue
    result = {}
    for name, items in candidates.items():
        outbounds = [item[1] for item in items]
        if len(outbounds) == 1:
            result[name] = outbounds[0]
        elif name == "us" and equivalent_ws_paths(outbounds):
            result[name] = outbounds
    return result


def fallback_profiles(raw):
    """Keep independent checks when the subscription is temporarily unavailable."""
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        result = {}
        for name, (hostname, _) in NODES.items():
            try:
                if valid_outbound(data.get(name), hostname):
                    result[name] = data[name]
            except (AttributeError, TypeError):
                continue
        return result
    except (ValueError, TypeError):
        return {}


def validate_subscription_url(url):
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "https" or parsed.hostname not in SUBSCRIPTION_HOSTS
            or parsed.username or parsed.password or parsed.port not in (None, 443)
            or parsed.fragment or not parsed.path.endswith("/xray/")):
        raise ValueError("unexpected subscription URL")
    return url


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_subscription_profiles(url):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    req = urllib.request.Request(validate_subscription_url(url), headers={"User-Agent": "Xray"})
    with opener.open(req, timeout=15) as response:
        if response.status != 200:
            raise ValueError("subscription unavailable")
        raw = response.read(1024 * 1024 + 1)
    if len(raw) > 1024 * 1024:
        raise ValueError("subscription too large")
    return subscription_profiles(json.loads(raw))


def probe_one(xray, outbound, expected):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = {"log": {"loglevel": "none"}, "inbounds": [{"listen": "127.0.0.1", "port": port,
              "protocol": "socks", "settings": {"auth": "noauth", "udp": False}}],
              "outbounds": [outbound]}
    env = {k: v for k, v in os.environ.items() if not k.lower().startswith("monitor_") and k.lower() not in
           ("http_proxy", "https_proxy", "all_proxy", "no_proxy")}
    proc = None
    try:
        proc = subprocess.Popen([xray, "run", "-c", "stdin:"], stdin=subprocess.PIPE,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
        proc.stdin.write(json.dumps(config).encode())
        proc.stdin.close()
        time.sleep(1)
        if proc.poll() is not None:
            return False
        for url in IP_CHECK_URLS:
            try:
                result = subprocess.run(["curl", "-fsS", "--noproxy", "", "--max-time", "15",
                                         "--socks5-hostname", f"127.0.0.1:{port}", url],
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20, env=env)
                if not result.returncode and ipaddress.ip_address(result.stdout.decode().strip()) == ipaddress.ip_address(expected):
                    return True
            except (ValueError, UnicodeError, subprocess.TimeoutExpired):
                pass
        return False
    except OSError:
        return False
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)


def retry(func, attempts=3):
    for index in range(attempts):
        if func():
            return True
        if index + 1 < attempts:
            time.sleep(3)
    return False


def main():
    statuses = dict.fromkeys((*NODES, "subscription"), "unknown")

    def save_result():
        path = os.environ.get("MONITOR_RESULT_FILE")
        if path:
            Path(path).write_text(json.dumps(statuses, sort_keys=True), encoding="utf-8")

    fallback = fallback_profiles(os.environ.pop("MONITOR_PROFILE_JSON", ""))
    try:
        url = validate_subscription_url(os.environ.pop("MONITOR_SUBSCRIPTION_URL"))
    except (KeyError, ValueError, TypeError):
        url = None
    profiles = {}
    if url:
        for attempt in range(3):
            try:
                profiles = fetch_subscription_profiles(url)
                break
            except (OSError, ValueError, TypeError, AttributeError, urllib.error.URLError):
                if attempt < 2:
                    time.sleep(3)
    subscription_complete = set(profiles) == set(NODES)
    statuses["subscription"] = "ok" if subscription_complete else ("failed" if url else "configuration_error")
    ok = subscription_complete
    for name, (_, expected) in NODES.items():
        started = time.monotonic()
        profile = profiles.get(name) or fallback.get(name)
        if profile is None:
            statuses[name] = "configuration_error"
        else:
            choices = profile if isinstance(profile, list) else [profile]
            result = any(retry(lambda candidate=candidate: probe_one(
                os.environ.get("XRAY_BIN", "xray"), candidate, expected)) for candidate in choices)
            statuses[name] = "ok" if result else "failed"
        print(f"NODE_{name.upper()}={statuses[name].upper()} check_seconds={time.monotonic() - started:.1f}", flush=True)
        ok &= statuses[name] == "ok"
    print(f"SUBSCRIPTION={statuses['subscription'].upper()}", flush=True)
    save_result()
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
