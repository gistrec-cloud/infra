#!/usr/bin/python3 -I
"""certbot DNS-01 hook for zones whose DNS lives outside Cloudflare (tls role).

The zone's _acme-challenge name is a CNAME to <domain>.<ALIAS_DOMAIN>, a name
inside a Cloudflare zone. Let's Encrypt follows the CNAME, so the TXT goes into
Cloudflare through the token the dns-cloudflare plugin already uses: the zone's
own DNS provider needs no API secret on the host.

certbot runs it as
  --manual-auth-hook "/etc/letsencrypt/cf-alias-hook.py auth"
  --manual-cleanup-hook "/etc/letsencrypt/cf-alias-hook.py cleanup"
with CERTBOT_DOMAIN (a wildcard arrives without "*.") and CERTBOT_VALIDATION.
The apex and the wildcard share one challenge name, and two hosts may renew the
same zone at once, so cleanup deletes only its own value.
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.cloudflare.com/client/v4"
ALIAS_CONF = "/etc/letsencrypt/cf-alias.conf"
CF_INI = "/etc/letsencrypt/dns-cloudflare.ini"
TTL = 60  # Cloudflare's floor


def setting(path, key):
    with open(path) as f:
        for line in f:
            k, sep, v = line.partition("=")
            if sep and k.strip() == key:
                return v.strip()
    sys.exit(f"{key} is missing in {path}")


def cf(method, path, token, body=None):
    req = urllib.request.Request(
        API + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            out = json.load(resp)
    except urllib.error.HTTPError as err:
        out = json.load(err)  # Cloudflare explains a 4xx in the JSON body
    if not out.get("success"):
        sys.exit(f"cloudflare {method} {path}: {out.get('errors')}")
    return out["result"]


def dig(*args):
    return subprocess.run(["dig", "+short", *args], capture_output=True, text=True, timeout=30).stdout


def main():
    mode = sys.argv[1] if len(sys.argv) == 2 else ""
    if mode not in ("auth", "cleanup"):
        sys.exit("usage: cf-alias-hook.py auth|cleanup")
    domain = os.environ["CERTBOT_DOMAIN"]
    value = os.environ["CERTBOT_VALIDATION"]
    alias = setting(ALIAS_CONF, "ALIAS_DOMAIN")
    token = setting(CF_INI, "dns_cloudflare_api_token")
    # Last two labels, as in the porkbun hooks: fine for our TLDs.
    zone = ".".join(alias.split(".")[-2:])
    name = f"{domain}.{alias}"

    zones = cf("GET", "/zones?" + urllib.parse.urlencode({"name": zone}), token)
    if not zones:
        sys.exit(f"cloudflare zone {zone} is not visible to the token")
    zone_id = zones[0]["id"]

    if mode == "cleanup":
        query = urllib.parse.urlencode({"type": "TXT", "name": name})
        for rec in cf("GET", f"/zones/{zone_id}/dns_records?{query}", token):
            if rec["content"].strip('"') == value:
                cf("DELETE", f"/zones/{zone_id}/dns_records/{rec['id']}", token)
        return

    # Without the CNAME Let's Encrypt only reports "no TXT record found". A
    # warning, not a stop: the local resolver sometimes answers empty.
    target = dig("CNAME", f"_acme-challenge.{domain}").strip().rstrip(".")
    if target != name:
        print(f"cf-alias-hook: _acme-challenge.{domain} must be a CNAME to {name}, resolves to {target or 'nothing'}", file=sys.stderr)

    cf("POST", f"/zones/{zone_id}/dns_records", token, {"type": "TXT", "name": name, "content": f'"{value}"', "ttl": TTL})

    # Let's Encrypt asks the authoritative servers; wait until one serves it.
    servers = dig("NS", zone).split()
    if not servers:
        sys.exit(f"no NS for {zone}")
    ns = servers[0]
    for _ in range(30):
        if value in dig("TXT", name, f"@{ns}"):
            # Every host renews this zone through the same name. A resolver
            # of Let's Encrypt that saw the other host's values in the last
            # TTL would miss ours (finland-01, 2026-12-12), so outlast it.
            time.sleep(TTL + 5)
            return
        time.sleep(10)
    sys.exit(f"TXT {name} not visible on {ns} after 300s")


if __name__ == "__main__":
    # A failed cleanup leaves a stale TXT behind, it must not fail the renewal.
    cleanup = sys.argv[1:] == ["cleanup"]
    try:
        main()
    except SystemExit as exc:
        if cleanup and exc.code:
            print(f"cf-alias-hook cleanup: {exc.code}", file=sys.stderr)
            sys.exit(0)
        raise
    except Exception as exc:  # noqa: BLE001 — certbot shows stderr, a traceback says nothing more
        if cleanup:
            print(f"cf-alias-hook cleanup: {exc}", file=sys.stderr)
            sys.exit(0)
        sys.exit(f"cf-alias-hook: {exc}")
