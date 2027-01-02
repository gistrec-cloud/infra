# gcore — geo-routed DNS

GeoDNS is paused by default. Each delegated name returns one A record for its
`origin` in `geo.json`, with a 30-second TTL. Delegation and the proxy vhosts
stay in place. To restore the routing below for all zones, set
`geodns_enabled = true` in `terraform.tfvars`, review the plan and apply it.

The names Cloudflare does not answer for. Russian ISPs throttle foreign origins,
so RF clients must land on an RF address while everyone else stays on the EU one.
Cloudflare geo-steers only on its paid Load Balancing, so such names are
delegated to Gcore one subdomain at a time — the parent zone stays where it is.

Which names are delegated is data — `names` in `geo.json` at the repository root
(see `geo.json.example`). That one file also drives the NS pair `terraform/dns`
writes into the parent zone and the proxy vhost the `nginx` role generates on the
far host, so adding a name is a single entry, not three edits that can drift
apart. Entries marked `"geo": false` are apex names: they get the front only — a
zone cannot be delegated one subdomain at a time.

```
gistrec.cloud (Cloudflare)
  └── <name>.gistrec.cloud  NS → ns1.gcorelabs.net, ns2.gcdn.services
        └── A  countries = ["ru"]  → russia-03
            A  default             → germany-03
```

The `front` field in `geo.json` determines whether the other host proxies
requests to the origin over WireGuard or serves them locally. The TLS wildcard
`*.gistrec.cloud` still covers every name and its DNS-01 still runs in the parent
zone, so delegation costs no cert work.

## Filter pipeline

Order matters — filters run as a chain, each narrowing what the next one sees:

1. `geodns` — keep records whose `meta` matches the client (country, here).
2. `default` — if nothing matched, fall back to records marked `default = true`.
   Without this a client outside every rule gets an empty answer.
3. `first_n` (limit 1) — return one record, not the whole survivor set.

## Setup

Token: 1Password item `gcore-token`, exported by the module's gitignored `.envrc` as
`TF_VAR_gcore_permanent_api_token`. The DNS **service must be enabled in the
Gcore panel first** — a fresh account reports every service as
`status=new, enabled=False`, and zone creation answers `403 forbidden action`
while listing zones still returns 200.

```bash
direnv exec terraform/gcore terraform -chdir=terraform/gcore plan
```

## Gotchas

- **TTL floor is 120s on the free plan** (`400` below that). That floor is also
  the failover floor: no geo or health change reaches a client faster.
- **`gcore_dns_zone` exposes no nameservers.** They are account-wide and fixed
  (vanity NS are Enterprise-only), so `dns/` carries them as a constant
  (`local.gcore_nameservers`) rather than reading them back from a zone.
- **NS and CNAME cannot coexist on a name**, so delegating meant deleting the old
  `glucose` CNAME in the same apply.
- **No healthchecks yet.** If russia-03 dies, RF clients keep getting its
  address. Adding `filter { type = "is_healthy" }` is the next step — note that
  when *every* healthcheck fails Gcore returns all records anyway, so it filters,
  it does not fail closed.

## Verifying geo rules when enabled

Query the Gcore nameservers directly — this works before delegation, so rules can
be checked without any downtime:

```bash
dig +short @ns1.gcorelabs.net glucose.gistrec.cloud A   # from the EU → germany-03
ssh russia-03 dig +short @ns1.gcorelabs.net glucose.gistrec.cloud A  # from RF → russia-03
```

## Object Storage

`storage.tf` — бакеты Яндекса в Люксембурге (`s-ed1`), те же имена. Два
`gcore_storage_s3`, у каждого своя пара ключей в state: «gistrec» для
приложений и «gistrec-backups» только под `gistrec-cloud` — ключ приложений
до бэкапов не дотягивается. Публичность бакета — bucket policy
(`scripts/s3-public-policy.py`), не флаг и не ACL. Имена бакетов глобальны на
локацию: удалённое имя занято ещё ~20 с (`409`). Service включается в панели
отдельно (`403 product is not activated`), а `api.gcore.com` из РФ не отвечает
по TLS — apply через SOCKS на finland-01. Копирование и cutover —
`docs/runbooks/s3-mirror.md`.
