---
name: cyberspace-mapping
description: Personal-budget cyberspace mapping (网络测绘) for AgentWorldHacker. Harvest every free/open mapping source — CT logs via crt.sh, Shodan InternetDB, DNS resolution, FOFA/ZoomEye point-budgeted search, optional Censys lookups — and run a Cloudflare Workers change-detection sentinel, normalizing everything into a local SQLite world-graph through the append-only awh.map.v1 protocol with built-in budget accounting. Use for ANY task involving network or cyberspace mapping, asset/subdomain/domain discovery, IP or certificate intelligence, building or querying the world graph, monitoring web targets for changes, or deciding how to spend scarce engine credits/points. Never performs active port scanning — free passive sources plus the sentinel are the entire surface by design.
---

# Cyberspace Mapping (网络测绘) — L0/L1 Harvest Layer

中文速览：本 skill 只做两件事——把免费测绘源（L0）薅到极致、用 Cloudflare Workers
哨兵（L1）对精选目标做变化探测。一切观测经 `awh.map.v1` 协议进入本地 SQLite
世界图，每一次花费先过预算闸。**不做主动端口扫描**（已决策：L3 出局，自购长期
资产仅用于语义测绘，那是另一个 skill 的事）。

## The one idea

Scanning is a commodity (a single gigabit machine can sweep IPv4 on one port in
<45 min — see ZMap). What is scarce for a personal operator:

1. **Engine credits/points** (Censys ~100 credits/month; FOFA/ZoomEye points) —
   every paid query must be worth it, and the burn must be ledgered.
2. **Target selection** — breadth is rented from free sources; value comes from
   watching the right few targets closely over time.

So the pipeline optimizes for: free breadth first, budgeted pivots second,
high-frequency change detection on a curated watchlist third. All of it lands
in one queryable graph.

## Quickstart

All commands run from the **workspace root** — where `config.json` lives
(`data/`, `config.json` are gitignored). The script's own directory joins
`sys.path` automatically, so `import maplib` works regardless of CWD:

```bash
cp skills/cyberspace-mapping/assets/config.example.json config.json   # then edit

# 1. collect (L0): refresh the subdomain universe from CT logs
python3 skills/cyberspace-mapping/scripts/collect.py ct example.com
python3 skills/cyberspace-mapping/scripts/collect.py dns --domain www.example.com

# 2. clean: inbox JSONL -> SQLite world graph (edges exist only after this)
python3 skills/cyberspace-mapping/scripts/clean.py

# 3. enrich the IPs that DNS just put into the graph (free, no key)
sqlite3 data/worldgraph.db "SELECT DISTINCT n2.value FROM edges e \
  JOIN nodes n1 ON e.src=n1.id JOIN nodes n2 ON e.dst=n2.id \
  WHERE e.predicate='resolves_to' LIMIT 200;" > data/ips.txt
python3 skills/cyberspace-mapping/scripts/collect.py internetdb --file data/ips.txt
python3 skills/cyberspace-mapping/scripts/clean.py

# 4. query (agent-facing, always JSON)
python3 skills/cyberspace-mapping/scripts/query.py new-domains --hours 24
python3 skills/cyberspace-mapping/scripts/query.py neighbors --type domain --value example.com
python3 skills/cyberspace-mapping/scripts/query.py history --type ip --value 1.2.3.4
```

Secrets are environment variables only (never in files): `FOFA_KEY`,
`ZOOMEYE_API_KEY`, `CF_API_TOKEN`, `AWH_DRIVE_KEY`.

## Pipeline

```
 L0 sources                L1 sentinel               own DB
 ────────────              ─────────────             ────────────────
 crt.sh / InternetDB       CF Worker cron +          data/inbox/*.jsonl
 DNS / FOFA / ZoomEye      HTTP drives       ──►     (append-only raw)
        │                        │                   │
        └──── awh.map.v1 envelopes ────►      clean.py (normalize,
                                               dedupe, hygiene)
                                                       │
                                                       ▼
                                          data/worldgraph.db (SQLite)
                                                       │
                                              query.py (JSON out)
```

Collectors are deliberately dumb: they validate nothing beyond their own API
payload and append envelopes to `data/inbox/`. All normalization lives in
`clean.py`. Raw lines are moved to `data/processed/` (never deleted), so the
DB can always be rebuilt when the protocol improves.

## Daily operation loop

A cron-shaped loop (the numbers are the deliberate free-tier squeeze):

1. `collect.py ct <watch-domains>` — refresh subdomain universe (crt.sh).
2. `collect.py dns --file <candidates>` — resolve new candidates.
3. `clean.py` — land the new nodes/edges before anything reads them.
4. `collect.py internetdb --file <new-ips>` — enrich exposure (free, no key;
   harvest the IPs from the graph as in the Quickstart).
5. `sentinel_pull.py --drive N` — spend the day's CF request budget on probes
   (N ≈ 300 runs × 46 targets; see references/sentinel.md for the math).
6. `sentinel_pull.py --pull`, then `clean.py` — drain batches, normalize.
7. `query.py budget` / `query.py stats` — watch the burn and the graph.

## Budget discipline (why it is not optional)

Censys gives ~100 credits/month; FOFA/ZoomEye points are finite; CF gives
100k requests/day. Every collector calls `budget_check()` before each paid
call, and every envelope carries `fetch_cost`. The `budget` table is the cost
side of the AgentWorldHacker bootstrapping ledger — when a human asks "can we
afford this query?", the answer comes from `query.py budget`, not from vibes.

## Files

Read these only when the task needs them:

| Path | Read when |
|---|---|
| `references/protocol.md` | Writing a new collector, changing claim semantics, or debugging rejected events |
| `references/sources.md` | Choosing a source, tuning quotas, spending FOFA/ZoomEye/Censys budgets, or calibrating unknown rate limits |
| `references/sentinel.md` | Deploying/driving the CF Worker, target-list format, capacity math |
| `scripts/maplib.py` | Shared library: protocol envelope, budget gate, HTTP helper, normalizers |
| `scripts/collect.py` | L0 collectors (ct / internetdb / dns / fofa / zoomeye) |
| `scripts/clean.py` | Inbox → SQLite: normalization, edges, hygiene |
| `scripts/query.py` | Read API over the graph (JSON) |
| `scripts/sentinel_worker.js` | The CF Worker itself |
| `scripts/sentinel_pull.py` | Home-side sentinel ops (--pull / --push-targets / --drive) |
| `assets/config.example.json` | Configuration skeleton (budgets, sleep times, sentinel IDs) |
| `assets/targets.example.json` | Sentinel target-list format |
| `evals/evals.json` | Draft test prompts for iterating on this skill |

## Capacity cheat sheet (verified 2026-11)

- Cloudflare Workers free: 100,000 requests/day; 50 subrequests/invocation
  (KV ops count — one probe run = 4 KV + 46 fetches); 6 simultaneous
  connections; 10 ms CPU/request; 5 cron triggers; KV 1,000 writes/day plus
  a separate 1,000 deletes/day. (docs:
  developers.cloudflare.com/workers/platform/limits/)
- Censys free (Platform): 100 credits/month, lookup = 1 credit, search = 5 —
  search API not available free; lookup endpoints only.
- Shodan InternetDB: free, no key, per-IP metadata; rate limit unpublished
  (calibrate; default here is a polite 1.2 s between calls, 10k/day cap).
- crt.sh: free, fragile — be gentle (default 5 s between domains).
- ZoomEye `api.zoomeye.ai/v2` + `zoomeyeai` SDK; FOFA `fofa.info` base64
  query API — both scriptable on free points.

## Guardrails

- This skill never sends packets beyond: public read-only APIs, DNS lookups,
  and ordinary HTTP GETs against a curated watchlist. No port scanning, no
  auth bypass, no exploit traffic. That is not a style preference — active
  scanning burns IP reputation, which is the scarcest personal asset.
- Probe targets must be endpoints you are entitled to access; keep request
  shapes indistinguishable from normal traffic; default sleeps exist for a
  reason — do not remove them to "go faster".
- Favicon hashes and query dialects differ per engine (mmh3 vs SHA-256);
  never copy a hash or query between engines. See references/sources.md.

## Calibration TODOs (first-week checklist)

1. Measure the real InternetDB rate limit; adjust `internetdb.sleep_seconds`
   and the daily cap.
2. Check actual ZoomEye/FOFA free point balances on the account pages; set
   `budget.fofa.cap` / `budget.zoomeye.cap` accordingly.
3. Confirm KV pagination cursor shape on your account (see
   `sentinel_pull.py`); adjust if the API differs.
4. Size the watchlist: N targets × desired frequency vs. drive budget
   (formula in references/sentinel.md).
