# L1 Sentinel — Cloudflare Workers change detection

A single Worker probes a curated watchlist and writes `awh.map.v1` events to
KV; the home side drains them into the inbox. The whole point of L1: **the
exit reputation spent is Cloudflare's, not yours**, and the daily request
budget (100k free) converts into high-frequency time-series on your top-N
targets.

## Free-tier math (the squeeze, verified 2026-11)

Per official limits (developers.cloudflare.com/workers/platform/limits/):

| Resource | Free value | Consequence |
|---|---|---|
| Requests | 100,000/day | each cron fire and each HTTP drive = 1 request |
| Subrequests | **50 per invocation** | one run = 4 KV ops + up to 46 fetches |
| Simultaneous connections | 6 | probes serialize; that is fine |
| CPU time | 10 ms/request | hash + a few regexes over ≤64 KiB only |
| Cron triggers | 5 per account | schedule shapes are limited |
| KV writes | 1,000/day | each run costs 2 writes (batch + cursor) |
| KV deletes | 1,000/day (separate quota) | home-side pulls delete ~1 key/run |

Subrequest accounting: per the Workers limits doc, KV operations count as
subrequests, so one run budgets 4 KV ops + 46 fetches = 50. The worker
hard-caps probes at 46 (`MAX_PROBES` in sentinel_worker.js).

Capacity model:

- Cron `*/10 * * * *` alone: 144 runs/day × 46 = **6,624 probes/day**.
- HTTP-driven runs (`sentinel_pull.py --drive N`, authenticated with
  `X-Drive-Key`): each is 1 request + up to 50 subrequests. Budget cap
  `sentinel-drive` (default 60,000/day) bounds them.
- **KV writes are the real ceiling**: 1,000/day free − 288 (cron) ≈ 712
  spare ÷ 2 writes/run ≈ **356 driven runs/day**. Default
  `sentinel.max_drive_runs` is 300 to leave headroom. Pull-side deletes
  (~1/run) draw from the separate 1,000/day delete quota, not writes.
- Total: (144 + 300) × 46 ≈ **20,400 probes/day ≈ 850 targets at hourly
  frequency**, zero cost. Raise `max_drive_runs` if you verify higher KV
  headroom or accept the paid $5 plan.

Sizing formula: `runs_needed = ceil(N_targets × freq_per_day / 46)`;
then `runs_needed ≤ 144 + max_drive_runs`, `2 × runs_needed ≤ 1000`
(KV writes), and `runs_needed ≤ 1000` (KV deletes, separate quota).

## Target list format (`assets/targets.example.json`)

```json
[
  {
    "id": "example-price",
    "url": "https://example.com/product/42",
    "method": "GET",
    "headers": {"Accept": "text/html"},
    "extract": [
      {"name": "price", "re": "\"price\"\\s*:\\s*\"?([0-9.]+)\"?"}
    ]
  }
]
```

- `id` — stable key for cursor rotation; keep it short and unique.
- `extract` — first capture group (or whole match) becomes an
  `extract:<name>` fact. Regexes run on the first 64 KiB of the body.
  Keep them simple: catastrophic backtracking burns the 10 ms CPU cap and
  kills the whole run.
- The Worker follows no redirects (`redirect: "manual"`) and records
  `http_status`, `content_type`, `etag`, `latency_ms`, `content_sha256`.

## Deploy (once)

```bash
cd skills/cyberspace-mapping/scripts    # wrangler runs where wrangler.toml is
npm install -g wrangler           # if missing
wrangler kv namespace create TARGETS   # note the id
wrangler kv namespace create RESULTS   # note the id
#   put both ids into wrangler.toml
wrangler secret put DRIVE_KEY     # random string; also export AWH_DRIVE_KEY
wrangler deploy
```

Then, from the **workspace root**, fill the `sentinel` section of
`config.json` (account id, both KV namespace ids, worker URL) and:

```bash
python3 skills/cyberspace-mapping/scripts/sentinel_pull.py \
  --push-targets skills/cyberspace-mapping/assets/targets.example.json
python3 skills/cyberspace-mapping/scripts/sentinel_pull.py --drive 2   # smoke test
python3 skills/cyberspace-mapping/scripts/sentinel_pull.py --pull
python3 skills/cyberspace-mapping/scripts/clean.py
python3 skills/cyberspace-mapping/scripts/query.py facts --predicate content_sha256 --hours 2
```

## Daily loop

1. `--drive N` where N = today's remaining KV-safe runs (start at 300).
2. `--pull` to drain batches into `data/inbox/`.
3. `clean.py`, then detect changes by comparing the two latest
   `content_sha256` / `extract:*` facts per url (`query.py history`).

## Guardrails

- Watchlist entries must be endpoints you are entitled to access; the probe
  is an ordinary GET indistinguishable from a normal visitor.
- Do not remove sleeps or caps to "go faster" — the caps are what keep this
  free and un-banned. If you need more, pay for Workers or add accounts
  you own.
- `DRIVE_KEY` protects `/probe` from third parties spending your quota.
  It is a secret: env var / `wrangler secret`, never in files.
