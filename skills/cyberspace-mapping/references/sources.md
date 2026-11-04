# L0 Source Catalog

Status labels: **[verified]** = checked against official docs or a 2026
hands-on writeup during skill creation; **[calibrate]** = real number must be
measured on your own account before relying on it. Quotas drift month to
month — the mechanics below are stable, the numbers are not.

## crt.sh (CT logs) — free, no key [verified endpoint / calibrate rate]

- Endpoint: `https://crt.sh/?q=%.<domain>&output=json`
- Role: **subdomain discovery** (the L0 breadth engine). One call per watched
  domain returns all SANs ever logged in CT for that tree.
- Quirks: slow and fragile (timeouts and 429s are normal); the JSON includes
  wildcard SANs (`*.example.com`) — the cleaner strips the wildcard label.
  Default politeness: 5 s between domains, 500 calls/day cap.
- Cost unit: request. Budget key: `crtsh`.
- Alternative for a real-time firehose: certstream (websocket, needs a
  third-party client lib) — out of scope for the zero-dependency core; bolt
  it on later if per-domain polling is not fresh enough.

## Shodan InternetDB — free, no key [verified free / calibrate rate]

- Endpoint: `https://internetdb.shodan.io/<ip>` →
  `{ip, ports[], hostnames[], tags[], vulns[], cpes[]}`
- Role: **exposure enrichment** for every IP the graph discovers (from DNS
  answers, FOFA/ZoomEye results, sentinel probes). Someone else already paid
  to scan; this is renting their burn for free.
- Quirks: rate limit unpublished. Default here: 1.2 s between calls, 10k/day
  cap — measure the real limit and adjust (`internetdb.sleep_seconds`).
- Cost unit: request. Budget key: `internetdb`.

## DNS resolution — free [verified mechanics]

- `socket.getaddrinfo()` via the system resolver. Zero extra infra.
- Role: turns candidate domains into `domain --resolves_to--> ip` edges.
- Budget key: `dns` (default cap 20k lookups/day, 0.2 s sleep).

## FOFA — free points, scriptable search [verified 2026 writeup]

- Endpoint: `https://fofa.info/api/v1/search/all?key=<FOFA_KEY>&qbase64=<b64>&fields=ip,port,host,title&size=N`
  (query must be base64-encoded; key via env `FOFA_KEY`).
- Role: **scriptable pivoting** — one of only two engines whose free tier
  allows scripted filtered search. Use for fingerprint pivots
  (`app="..."`, `icon_hash="..."`, `title="..."`, `cert.subject="..."`).
- Quirks: row caps on free (body-queries cap lower than cert/banner); F-coin
  tolls beyond quota; honeypot filter is a paid capability. Balances move —
  check the account page and set `budget.fofa.cap` accordingly.
- Cost unit: point (1 per API call here). Budget key: `fofa`.

## ZoomEye — free points, scriptable search [verified 2026 writeup]

- API base moved to `api.zoomeye.ai` (v2), auth via `API-KEY` header; the
  official client is the `zoomeyeai` Python SDK (optional dependency —
  `pip install zoomeyeai`), used by `collect.py zoomeye`.
- Role: same as FOFA; strongest on Asian infrastructure. High-value fields
  come back "protected" until you pay — treat missing fields as normal.
- Cost unit: point. Budget key: `zoomeye`.

## Censys — free tier is lookup-only [verified 2026 writeup]

- The new Platform gives ~100 credits/month: standard search = 5 credits
  (web UI only — the search API refuses free tokens), single-asset lookup =
  1 credit. Old `censys-python` SDK is dead; use `censys-platform`:

  ```python
  from censys_platform import SDK
  with SDK(personal_access_token=os.environ["CENSYS_PAT"]) as sdk:
      host = sdk.host.get("1.2.3.4")   # lookup endpoint, free-tier allowed
  ```

- Role: **surgical pivots only** (~80 lookups + ~20 searches/month). It is a
  precision instrument, not a bulk source. No collector shipped for it yet
  (v1) — wire the SDK in when a task actually needs it, through the same
  `budget_check` gate with key `censys`, period `month`, cap 100.
- Free extra: the `twist()` function (typosquat finder) is free in the UI.

## Cross-engine gotchas [verified 2026 writeup]

- Same question, four dialects (exposed Modbus in PH):
  Shodan `port:502 country:PH` · Censys
  `host.services.port=502 and host.location.country="Philippines"` ·
  ZoomEye `port="502" && country="PH"` · FOFA `port="502" && country="PH"`.
- Favicon hashes are **not portable**: Shodan `http.favicon.hash` and FOFA
  `icon_hash` use MurmurHash3; ZoomEye takes MD5 or mmh3; Censys keys on
  SHA-256. Copying a hash across engines silently returns nothing.
- ZoomEye `port` filter does not accept multiple ports in one filter —
  chain with `||`.

## Spending heuristics (the "sweet spot" encoded)

1. Free-first: crt.sh + InternetDB + DNS cost nothing but politeness —
   saturate them before touching point/credit budgets.
2. FOFA/ZoomEye points buy **pivot queries that expand the candidate
   universe** (a fingerprint that finds more of a thing you already value),
   not idle curiosity browsing.
3. Censys credits are the most expensive unit in the system — one lookup
   must answer a question nothing else can.
4. Every spend lands in `query.py budget`; if the ledger says no, the answer
   is no.
