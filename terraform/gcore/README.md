# gcore — geo-routed DNS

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
        └── A  94.228.125.88  countries = ["ru"]   → russia-03
            A  62.238.12.36   default              → finland-01
```

What the RF address serves differs per service, and the routing does not care:
`glucose` renders its own page there from the local replica, the rest proxy back
to finland-01 over wg (`ansible/apps.yml`, the `*-rf` entries). The TLS wildcard
`*.gistrec.cloud` still covers every name and its DNS-01 still runs in the parent
zone, so delegation costs no cert work.

## Whole zones

A name marked `"apex": true` in `geo.json` is a whole zone moved to Gcore
(`a1x.tech`): the registrar points its NS at `ns1.gcorelabs.net` and
`ns2.gcdn.services`, `terraform/dns` writes no NS pair for it, and Gcore must
carry every record of the zone, not just the geo A. Those records live in
`zone_records` (`terraform.tfvars`, shape in the example); records with one
name and type form one RRset. TXT goes in unquoted. `_acme-challenge.<zone>` is
a CNAME into Cloudflare for the `tls` role (`tls_alias_zones`).

Move order: copy the records here and apply, check them against the Gcore
servers (below), roll out the front, and only then change NS at the registrar.
Remove the zone from `terraform/dns` once the old NS have expired from caches:
the `.tech` delegation carries 900 s, but Cloudflare answers its own NS with
86400 s, so give it two days.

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

## Verifying geo rules

Query the Gcore nameservers directly — this works before delegation, so rules
and a moved zone's records can be checked without any downtime:

```bash
dig +short @ns1.gcorelabs.net glucose.gistrec.cloud A   # from the EU → 62.238.12.36
ssh russia-03 dig +short @ns1.gcorelabs.net glucose.gistrec.cloud A  # from RF → 94.228.125.88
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
