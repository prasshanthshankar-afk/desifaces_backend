#!/usr/bin/env python3
"""DEV-only canonical ingress repair; preserve running containers and rollback on failure."""
import datetime
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

HOST = "desifaces-dev"
DOMAIN = "dev-api.desifaces.ai"
WEB = "dev-app.desifaces.ai"
SITE = Path("/etc/nginx/sites-enabled/desifaces-dev")
ROUTES = {
    "core": ("df-svc-core", 18000, 8000),
    "face": ("df-svc-face", 18003, 8003),
    "audio": ("df-svc-audio", 18004, 8004),
    "dashboard": ("df-svc-dashboard", 18005, 8005),
    "fusion-extension": ("df-svc-fusion-extension", 18006, 8006),
    "music": ("df-svc-music", 18007, 8007),
    "commerce": ("df-svc-commerce", 18008, 8008),
    "pricing": ("df-svc-pricing", 18009, 8009),
    "marketing": ("df-svc-marketing", 18010, 8010),
    "director": ("df-svc-director", 18011, 8011),
    "assistant": ("df-svc-assistant", 18012, 8012),
}
V3 = ("core", "face", "audio", "dashboard", "fusion-extension",
      "pricing", "director", "assistant", "fusion")
NEW_ALIASES = {"director": "director-v3", "assistant": "assistant-v3",
               "video": "fusion-v3"}
DEV_NAMES = {DOMAIN, WEB, "104.211.17.229"}


def run(*args):
    return subprocess.check_output(args, text=True).strip()


def req(url, *, local_host=None, payload=None):
    args = ["curl", "--noproxy", "*", "-sS", "--connect-timeout", "4",
            "--max-time", "12", "-w", "\n%{http_code}"]
    if local_host:
        args += ["--resolve", local_host + ":443:127.0.0.1", "-k"]
    if payload is not None:
        args += ["-H", "Content-Type: application/json", "--data", payload]
    result = run(*args, url)
    body, code = result.rsplit("\n", 1)
    return int(code), body


def health(url, *, local_host=None):
    code, body = req(url, local_host=local_host)
    try:
        data = json.loads(body)
    except (ValueError, TypeError):
        raise RuntimeError(f"Non-JSON health response: {url} HTTP={code}")
    if code != 200 or not isinstance(data, dict) or not (
            data.get("ok") is True or data.get("status") == "ok"):
        raise RuntimeError(f"Service not healthy: {url} HTTP={code}")
    print(f"HEALTH=PASS {url}", flush=True)


def ports(name):
    if run("docker", "inspect", "--format", "{{.State.Running}}", name) != "true":
        raise RuntimeError(f"Container not running: {name}")
    return json.loads(run("docker", "inspect", "--format",
                          "{{json .NetworkSettings.Ports}}", name)) or {}


def has_port(data, port):
    return any(b.get("HostIp") == "127.0.0.1" and b.get("HostPort") == str(port)
               for bindings in data.values() for b in (bindings or []))


def matcher(route):
    return re.compile(r"(?m)^([ \t]*location[ \t]+(?:\^~[ \t]+)?/"
                      + re.escape(route) + r"/[ \t]*\{)([^{}]*)(\})")


def replace_route(config, route, target, allowed):
    matches = list(matcher(route).finditer(config))
    if len(matches) != 1:
        raise RuntimeError(f"Expected exactly one explicit location /{route}/; found {len(matches)}")
    m = matches[0]
    proxies = list(re.finditer(r"\bproxy_pass\s+http://([^/;\s]+)/\s*;", m[2]))
    if len(proxies) != 1 or proxies[0][1] not in allowed | {target}:
        raise RuntimeError(f"Unexpected proxy declaration for /{route}/")
    proxy = proxies[0]
    body = m[2][:proxy.start(1)] + target + m[2][proxy.end(1):]
    return config[:m.start()] + m[1] + body + m[3] + config[m.end():]


def make_candidate(config, targets):
    names = re.findall(r"(?m)^\s*server_name\s+([^;]+);", config)
    if not names or not any(DOMAIN in n.split() for n in names):
        raise RuntimeError("DEV virtual host not located")
    if any(set(n.split()) - DEV_NAMES for n in names):
        raise RuntimeError("Site contains a non-DEV server_name; refusing edit")
    for route, (_, new, old) in ROUTES.items():
        if route in NEW_ALIASES:
            continue
        config = replace_route(config, route, targets[route],
                               {f"127.0.0.1:{old}", f"127.0.0.1:{new}"})
    # Only accept the exact known fusion loopback targets or a current verified
    # dev bridge IP. A previous bridge target on df-net may need refreshing.
    fusion_allowed = {"127.0.0.1:8002", "127.0.0.1:18002"}
    for route in ("fusion", "fusion-v3", "video"):
        for m in matcher(route).finditer(config):
            p = re.search(r"\bproxy_pass\s+http://([^/;\s]+)/\s*;", m[2])
            if p:
                a, _, port = p[1].rpartition(":")
                try:
                    address = ipaddress.ip_address(a)
                    if address.version == 4 and address in ipaddress.ip_network("172.18.0.0/16") and port == "8002":
                        fusion_allowed.add(p[1])
                except ValueError:
                    pass
    for route in V3:
        expected = targets[route]
        prior = fusion_allowed if route == "fusion" else {expected}
        config = replace_route(config, route + "-v3", expected, prior)
    config = replace_route(config, "fusion", targets["fusion"], fusion_allowed)
    for route, source in NEW_ALIASES.items():
        expected = targets["fusion" if route == "video" else route]
        if matcher(route).search(config):
            allowed = fusion_allowed if route == "video" else {expected}
            config = replace_route(config, route, expected, allowed)
            continue
        src = list(matcher(source).finditer(config))
        if len(src) != 1:
            raise RuntimeError(f"Cannot safely clone /{source}/")
        m = src[0]
        alias_header = m[1].replace("/" + source + "/", "/" + route + "/", 1)
        config = config[:m.end()] + "\n" + alias_header + m[2] + m[3] + config[m.end():]
    return config


def atomic_write(site, data, info):
    fd, path = tempfile.mkstemp(prefix=".dev-ingress-", dir=site.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(path, info.st_mode & 0o7777)
        os.chown(path, info.st_uid, info.st_gid)
        os.replace(path, site)
    finally:
        if os.path.exists(path):
            os.unlink(path)


def validate_ingress():
    for route in [*ROUTES, "fusion", "video", *(r + "-v3" for r in V3)]:
        health(f"https://{DOMAIN}/{route}/api/health", local_host=DOMAIN)
    # Empty request tests real authentication routing without credentials.
    status, body = req(f"https://{DOMAIN}/core/api/auth/login",
                       local_host=DOMAIN, payload="{}")
    if status not in (400, 401, 403, 422) or not isinstance(json.loads(body), dict):
        raise RuntimeError(f"Login route not responding as expected: HTTP={status}")
    print(f"AUTH_ROUTE=PASS HTTP={status} (no credentials sent)")
    status, body = req(f"https://{WEB}/auth/login", local_host=WEB)
    if status != 200 or "<html" not in body.lower():
        raise RuntimeError(f"DEV web login route failed: HTTP={status}")
    print("DEV_WEB_LOGIN=PASS")


def main():
    if os.geteuid() != 0 or run("hostname", "-s") != HOST:
        raise RuntimeError("Root on desifaces-dev required")
    if not SITE.exists() or not SITE.resolve().is_file():
        raise RuntimeError("Expected DEV Nginx site missing")
    if "/etc/nginx/" not in str(SITE.resolve()):
        raise RuntimeError("Unexpected Nginx site path")
    subprocess.run(["nginx", "-t"], check=True)
    subprocess.run(["systemctl", "is-active", "--quiet", "nginx"], check=True)

    targets = {}
    for route, (name, new, _) in ROUTES.items():
        if not has_port(ports(name), new):
            raise RuntimeError(f"Expected loopback mapping missing for {name}:{new}")
        targets[route] = f"127.0.0.1:{new}"
        health("http://" + targets[route] + "/api/health")

    fusion_ports = ports("df-svc-fusion")
    if has_port(fusion_ports, 18002):
        fusion, mode = "127.0.0.1:18002", "LOOPBACK"
    else:
        networks = json.loads(run("docker", "inspect", "--format",
                                  "{{json .NetworkSettings.Networks}}", "df-svc-fusion"))
        address = ipaddress.ip_address(networks["df-net"]["IPAddress"])
        if address.version != 4 or address not in ipaddress.ip_network("172.18.0.0/16"):
            raise RuntimeError("Unexpected Fusion bridge IP")
        fusion, mode = f"{address}:8002", "CURRENT_DEV_BRIDGE_IP"
    targets["fusion"] = fusion
    health("http://" + fusion + "/api/health")
    print("FUSION_UPSTREAM=" + mode, flush=True)

    site = SITE.resolve()
    original = site.read_bytes()
    info = site.stat()
    candidate = make_candidate(original.decode("utf-8"), targets).encode("utf-8")
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + str(os.getpid())
    backup = Path("/var/backups") / ("desifaces-dev-ingress-" + stamp)
    backup.mkdir(mode=0o700)
    shutil.copy2(site, backup / "desifaces-dev.before")
    (backup / "desifaces-dev.candidate").write_bytes(candidate)
    print("BACKUP=" + str(backup), flush=True)
    changed = candidate != original
    if site.read_bytes() != original:
        raise RuntimeError("Nginx site changed concurrently; refusing mutation")
    try:
        if changed:
            atomic_write(site, candidate, info)
            subprocess.run(["nginx", "-t"], check=True)
            subprocess.run(["systemctl", "reload", "nginx"], check=True)
        validate_ingress()
    except BaseException:
        if changed:
            atomic_write(site, original, info)
            subprocess.run(["nginx", "-t"], check=True)
            subprocess.run(["systemctl", "reload", "nginx"], check=True)
            print("DEV_INGRESS_ROLLBACK=PASS", flush=True)
        raise
    print("DEV_INGRESS_LOCAL_CERTIFICATION=PASS")
    print("FUSION_PERMANENT_LOOPBACK_BINDING=" +
          ("PRESENT" if mode == "LOOPBACK" else "PENDING_MANAGED_RECREATE"))
    print("CONTAINERS_RESTARTED=NO")
    print("DATABASE_MODIFIED=NO")
    print("PRODUCTION_TOUCHED=NO")


if __name__ == "__main__":
    main()
