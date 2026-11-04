# awh.map.v1 — Ingest Protocol

One envelope per observation, one JSON object per line. Writers append to
`data/inbox/<source>-<timestamp>-<uuid>.jsonl.pending`, fsync, then rename to
`.jsonl` when complete. The cleaner ignores incomplete `.pending` batches.
After `clean.py` succeeds the
file is **moved** (never deleted) to `data/processed/`, so the graph is always
replayable from raw.

## Envelope

```json
{
  "schema": "awh.map.v1",
  "source": "ct-crtsh",
  "observed_at": "2026-11-04T03:14:15Z",
  "subject": {"type": "domain", "value": "www.example.com"},
  "claims": [
    {"predicate": "ct_seen", "value": {"issuer": "...", "not_after": "..."},
     "confidence": 1.0}
  ],
  "fetch_cost": {"unit": "request", "amount": 1}
}
```

Field rules:

- `schema` — must be exactly `awh.map.v1`; anything else is dropped by the
  cleaner (counted in `bad_schema`).
- `source` — stable collector id: `ct-crtsh`, `internetdb`, `dns`, `fofa`,
  `zoomeye`, `urlscan`, `ripestat`, `censys`, `sentinel-cf`. New sources must register a budget entry (see
  below) or every call will be refused.
- `observed_at` — RFC 3339 UTC. Collectors set it at write time.
- `subject.type` — `ip` | `domain` | `url` | `cert`.
- `fetch_cost` — observation-level cost annotation, not an additive invoice.
  Several observations may come from one request; use the `budget` table for
  local gates, and reconcile vendor billing separately. Optional collectors use request caps, not vendor points or credits;
  vendor billing requires separate account-specific calibration.
- `target_id` — optional provenance field on sentinel events (the watchlist
  entry id); the cleaner ignores it.

## Subject normalization (done by the cleaner, not collectors)

- `ip`: canonical form via `ipaddress`; non-routable (private, reserved,
  bogon) addresses are **dropped** when `drop_bogons` is true (default).
- `domain`: lowercase, trailing dot stripped, wildcard labels (`*.`)
  stripped, punycode via IDNA. Anything containing `/`, `:`, whitespace, or
  a leftover `*` is rejected.
- `url`: must start with `http://` or `https://`. The cleaner also derives
  `url --belongs_to--> domain` automatically (or ip for IP-literal URLs).
- `cert`: lowercase hex fingerprint (SHA-256 preferred).

## Claims

Two kinds:

1. **Edge claims** — assert a relation between the subject and another node.
   The cleaner upserts both nodes and the edge (first_seen/last_seen/last_source).
   Times use the original UTC observation; out-of-order imports preserve min/max.
   Edges retain only first/last times; raw batches retain relation history:

   | predicate | from → to | produced by |
   |---|---|---|
   | `resolves_to` | domain → ip | dns (value `{"ip": ...}`) |
   | `hostname` | ip → domain | internetdb, fofa, zoomeye (`hostnames` lists) |
   | `san_includes` | cert → domain | (future cert-bearing sources) |
   | `belongs_to` | url → domain/ip | derived by the cleaner |

2. **Fact claims** — everything else. Append-only rows in `facts` with
   `observed_at`, `source`, `confidence`. History is the point: the world
   graph is a time series, not a snapshot.

Current fact vocabulary (open-ended; new predicates need no migration):

| predicate | meaning | typical source |
|---|---|---|
| `ct_seen` | certificate observed in CT logs covering this domain | ct-crtsh |
| `dns_result` | one system-resolver outcome, including negative/error results; see below | dns |
| `ports_open` | list of open ports (internetdb emits bare port numbers) | internetdb |
| `port_open` | legacy single port `{port, transport}`; lacks website association | old fofa, zoomeye |
| `tags` / `vulns` / `cpes` | engine enrichments | internetdb |
| `http_title` | legacy unqualified page title | old fofa, zoomeye |
| `service_observation` | one tuple of URL/domain/IP/port/transport/title/source_observed_at | fofa, zoomeye |
| `web_observation` | one existing scan: scan_id, page and contacted resources, source_observed_at | urlscan |
| `network_info` | routing prefix and announcing ASNs, query_time | ripestat |
| `asset_lookup` | typed asset_id and selected nested service/certificate/endpoint metadata | censys |
| `http_status`, `content_type`, `etag`, `latency_ms` | response metadata | sentinel-cf |
| `content_sha256` | SHA-256 of first 64 KiB of body | sentinel-cf |
| `extract:<name>` | regex extraction from body (e.g. `extract:price`) | sentinel-cf |
| `error` | probe failure (timeout, network) | sentinel-cf |

### DNS outcome

Every completed DNS attempt emits `dns_result` using the existing facts table:
`{status, resolver: "system", addresses, address_scope, filtered_addresses?}`.
Statuses are `resolved`, `no_address`, `temporary_error`, and `error`.
Resolver errors include the numeric `error_code` or exception class `error_type`,
never raw error text. `getaddrinfo` does not provide authoritative DNS RCODEs:
`EAI_NONAME`/`EAI_NODATA` mean `no_address`, not proven NXDOMAIN.
When drop_bogons is enabled, addresses contains only public IPs and
filtered_addresses counts omitted addresses. `resolved` can therefore have an
empty public address list. Successful addresses also emit historical resolves_to edges.

Budget refusal makes no DNS request and emits no DNS outcome. An interrupted
process may leave no completed outcome. Old databases also lack this predicate:
do not backfill negative results from missing edges or refresh_state. Existing
facts remain compatible; new outcomes accumulate at the next normal refresh.
The latest outcome is selected by observed_at then fact id; historical edges
do not override newer outcomes. `query.py domains` returns ct/dns arrays, latest per source (and per resolver for DNS).
The dns_status field is no_observation when the DNS array is empty, otherwise observed.
Each DNS entry has its own outcome/freshness; conflicting sources are never collapsed.
The scheduled IP enrichment uses only the latest local dns outcome, which must be recent and resolved.

URL/port/title remain together in service_observation; old independent IP facts
cannot be joined to reconstruct certain website attribution. URLs from optional
collectors omit userinfo/query/fragment; scan_id or asset_id preserves provenance.
Unavailable upstream timestamps stay null. No schema migration is required.

CT certificate validity and upstream engine scan time differ from observed_at,
which is the collector's retrieval time. No implicit online/service-ownership
claim follows from certificate coverage or shared-IP metadata.

Change detection is a query-time concern: compare the two most recent
`content_sha256` / `http_status` / `extract:*` facts for a url node. Storing
snapshots beats storing diffs — diffs can always be recomputed, snapshots
cannot.

## Budget events

Every collector wraps spend in `maplib.budget_check(db, cfg, source, units)`
**before** the network call. The `budget` table is keyed by
`(period, source)` where period uses UTC and is `YYYY-MM-DD` (default) or `YYYY-MM`
(monthly, e.g. censys). Missing budget config for a source = the call is
refused. Free-but-politeness-limited sources (crt.sh, internetdb, dns) have
code defaults; optional sources must be configured explicitly in
`config.json` with authorized request caps. Legacy point/credit configs are refused;
changing a unit within an existing period is also refused. Preserve the ledger and
use a new instance or a later period after recalibration. Deduction is serialized by an immediate SQLite
transaction. Budgeted stdlib HTTP collectors make one attempt; later retries
pass through the gate again. Host refresh_state records attempts to avoid tight
retry loops; it does not assert successful observations.

## Hygiene rules (clean.py)

0. `processed_files` is committed with observations before the file moves;
   retries after that commit only move the already-applied batch. A cleaner
   process lock prevents two cleaners from importing the same batch.
1. Bogon/private IP drop (config `drop_bogons`, default true).
2. Domain normalization as above; invalid subjects are counted, not fatal —
   one bad line never kills a batch.
3. Malformed JSON or wrong schema: counted (`bad_json`, `bad_schema`), line
   skipped. The file still moves to `processed/` only after the whole file
   is consumed — a half-cleaned inbox file would double-apply on retry.
4. Edges are idempotent (upsert); facts are append-only by design.

## Extending

New collector checklist:

1. Pick a `source` id; add budget defaults or config entry. Note the budget
   key is not always the source id (`ct-crtsh` → `crtsh`,
   `sentinel-cf` → `sentinel-drive`) — check `maplib.DEFAULT_BUDGETS`.
2. Emit envelopes via `maplib.event()` + `maplib.InboxWriter` — never write
   JSONL by hand, never touch the DB from a collector.
3. Prefer fact claims; add an edge claim only when the relation is between
   two first-class nodes.
4. Run `clean.py` and `query.py history` on a small batch before scaling.
