# awh.map.v1 — Ingest Protocol

One envelope per observation, one JSON object per line, appended to
`data/inbox/<source>-<timestamp>-<pid>.jsonl`. After `clean.py` succeeds the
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
  `zoomeye`, `sentinel-cf`. New sources must register a budget entry (see
  below) or every call will be refused.
- `observed_at` — RFC 3339 UTC. Collectors set it at write time.
- `subject.type` — `ip` | `domain` | `url` | `cert`.
- `fetch_cost` — optional but expected for anything with a quota; this is
  what makes the burn ledger auditable after the fact.
- `target_id` — optional provenance field on sentinel events (the watchlist
  entry id); the cleaner ignores it.

## Subject normalization (done by the cleaner, not collectors)

- `ip`: canonical form via `ipaddress`; non-routable (private, reserved,
  bogon) addresses are **dropped** when `drop_bogons` is true (default).
- `domain`: lowercase, trailing dot stripped, wildcard labels (`*.`)
  stripped, punycode via IDNA. Anything containing `/`, `:`, whitespace, or
  a leftover `*` is rejected.
- `url`: must start with `http://` or `https://`. The cleaner also derives
  `url --belongs_to--> domain` automatically.
- `cert`: lowercase hex fingerprint (SHA-256 preferred).

## Claims

Two kinds:

1. **Edge claims** — assert a relation between the subject and another node.
   The cleaner upserts both nodes and the edge (first_seen/last_seen/last_source):

   | predicate | from → to | produced by |
   |---|---|---|
   | `resolves_to` | domain → ip | dns (value `{"ip": ...}`) |
   | `hostname` | ip → domain | internetdb, fofa, zoomeye (`hostnames` lists) |
   | `san_includes` | cert → domain | (future cert-bearing sources) |
   | `belongs_to` | url → domain | derived by the cleaner |

2. **Fact claims** — everything else. Append-only rows in `facts` with
   `observed_at`, `source`, `confidence`. History is the point: the world
   graph is a time series, not a snapshot.

Current fact vocabulary (open-ended; new predicates need no migration):

| predicate | meaning | typical source |
|---|---|---|
| `ct_seen` | certificate observed in CT logs covering this domain | ct-crtsh |
| `ports_open` | list of open ports (internetdb emits bare port numbers) | internetdb |
| `port_open` | single port `{port, transport}` | fofa, zoomeye |
| `tags` / `vulns` / `cpes` | engine enrichments | internetdb |
| `http_title` | page title | fofa, zoomeye |
| `http_status`, `content_type`, `etag`, `latency_ms` | response metadata | sentinel-cf |
| `content_sha256` | SHA-256 of first 64 KiB of body | sentinel-cf |
| `extract:<name>` | regex extraction from body (e.g. `extract:price`) | sentinel-cf |
| `error` | probe failure (timeout, network) | sentinel-cf |

Change detection is a query-time concern: compare the two most recent
`content_sha256` / `http_status` / `extract:*` facts for a url node. Storing
snapshots beats storing diffs — diffs can always be recomputed, snapshots
cannot.

## Budget events

Every collector wraps spend in `maplib.budget_check(db, cfg, source, units)`
**before** the network call. The `budget` table is keyed by
`(period, source)` where period is `YYYY-MM-DD` (default) or `YYYY-MM`
(monthly, e.g. censys). Missing budget config for a source = the call is
refused. Free-but-politeness-limited sources (crt.sh, internetdb, dns) have
code defaults; credit/point sources must be configured explicitly in
`config.json` so a human decides what "affordable" means.

## Hygiene rules (clean.py)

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
