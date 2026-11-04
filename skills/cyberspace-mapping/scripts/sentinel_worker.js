// AWH Sentinel — L1 change-detection probe on Cloudflare Workers (free tier).
//
// Free-tier budget this is designed around (verify at
// https://developers.cloudflare.com/workers/platform/limits/):
//   - 100,000 requests/day (cron fires + HTTP drives count; subrequests do not)
//   - 50 external subrequests/invocation; internal services have a separate cap
//   - 6 simultaneous open connections -> probes serialize; fine
//   - 10 ms CPU per request           -> light work only; heavy parsing at home
//   - 5 cron triggers per account
//   - KV 1,000 writes/day free        -> each run costs 2 (batch + cursor)
//
// Two triggers:
//   - scheduled: the cron in wrangler.toml (every 10 min) probes up to 46 targets/run
//   - HTTP /probe?limit=50 with X-Drive-Key: driven by sentinel_pull.py
//     --drive, which spends the day's request budget deliberately.
//
// Results land as one KV key per run (sentinel/batch/<ts>-<uuid>) containing
// an array of awh.map.v1 events. The home side copies them via
// the CF API (sentinel_pull.py --pull), retaining cloud batches.

// Keep a conservative 46-probe ceiling; each run also uses 4 internal KV ops.
const MAX_PROBES = 46; // conservative cap, not a guarantee of throughput
const BODY_LIMIT = 65536; // bytes hashed/extracted — bounded input; actual CPU use still needs calibration

export default {
  async scheduled(event, env, ctx) {
    await runProbes(env, MAX_PROBES);
  },

  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    if (url.pathname === "/health") {
      return Response.json({ ok: true, schema: "awh.map.v1" });
    }
    if (url.pathname !== "/probe") {
      return new Response("not found", { status: 404 });
    }
    const driveKey = request.headers.get("x-drive-key");
    if (!env.DRIVE_KEY || driveKey !== env.DRIVE_KEY) {
      return new Response("not found", { status: 404 });
    }
    const parsed = parseInt(url.searchParams.get("limit") ||
                            String(MAX_PROBES), 10);
    const limit = Math.min(
      Number.isFinite(parsed) && parsed > 0 ? parsed : MAX_PROBES,
      MAX_PROBES
    );
    const result = await runProbes(env, limit);
    return Response.json(result);
  },
};

async function runProbes(env, limit) {
  const raw = await env.TARGETS.get("targets");
  const targets = raw ? JSON.parse(raw) : [];
  if (!Array.isArray(targets) || targets.length === 0) {
    return { ok: true, probed: 0, total: 0, reason: "no targets" };
  }
  // Rotate through the target list across invocations via a cursor, so
  // ceil(N / limit) invocations cover the whole list exactly once.
  const cursor = await env.TARGETS.get("cursor");
  let start = 0;
  if (cursor) {
    const idx = targets.findIndex((t) => String(t.id) === cursor);
    if (idx >= 0) start = (idx + 1) % targets.length;
  }
  const picked = [];
  for (let i = 0; i < targets.length && picked.length < limit; i++) {
    picked.push(targets[(start + i) % targets.length]);
  }
  const events = [];
  const deadline = Date.now() + 60000;
  let last = null;
  for (const t of picked) {
    if (Date.now() >= deadline) break;
    if (!t || !t.url) continue;
    events.push(await probeOne(t));
    last = t;
  }
  const key = "sentinel/batch/" + Date.now() + "-" + crypto.randomUUID();
  await env.RESULTS.put(key, JSON.stringify(events));
  // Cursor advances only after the batch is durable: if the put above
  // throws, the next run re-probes the same slice (at-least-once beats
  // silently skipping it).
  await env.TARGETS.put("cursor", last && last.id != null ? String(last.id) : "");
  return { ok: true, probed: events.length, total: targets.length, batch: key };
}

async function probeOne(t) {
  const ev = {
    schema: "awh.map.v1",
    source: "sentinel-cf",
    // second-precision, matching maplib.iso_now() so string comparisons
    // across sources stay consistent
    observed_at: new Date().toISOString().slice(0, 19) + "Z",
    subject: { type: "url", value: t.url },
    claims: [],
    target_id: t.id || t.url,
  };
  const started = Date.now();
  try {
    const res = await fetch(t.url, {
      method: t.method || "GET",
      headers: t.headers || {},
      redirect: "manual",
      signal: AbortSignal.timeout(8000), // also frees the connection slot
    });
    ev.claims.push({ predicate: "http_status", value: res.status });
    ev.claims.push({
      predicate: "content_type",
      value: res.headers.get("content-type") || null,
    });
    ev.claims.push({ predicate: "etag", value: res.headers.get("etag") || null });
    ev.claims.push({ predicate: "latency_ms", value: Date.now() - started });

    if (res.body) {
      const buf = await readLimited(res.body, BODY_LIMIT);
      if (buf.byteLength > 0) {
        const digest = await crypto.subtle.digest("SHA-256", buf);
        ev.claims.push({
          predicate: "content_sha256",
          value: [...new Uint8Array(digest)]
            .map((b) => b.toString(16).padStart(2, "0"))
            .join(""),
        });
        const text = new TextDecoder().decode(buf);
        for (const ex of t.extract || []) {
          try {
            const m = text.match(new RegExp(ex.re));
            if (m) ev.claims.push({
              predicate: "extract:" + ex.name, value: m[1] != null ? m[1] : m[0],
            });
          } catch (_) { /* bad regex in target spec; skip it */ }
        }
      }
    }
  } catch (err) {
    ev.claims.push({
      predicate: "error",
      value: String((err && err.message) || err),
    });
  }
  return ev;
}

async function readLimited(body, limit) {
  const reader = body.getReader();
  const chunks = [];
  let received = 0;
  while (received < limit) {
    const { done, value } = await reader.read();
    if (done) break;
    chunks.push(value);
    received += value.byteLength;
  }
  try { await reader.cancel(); } catch (_) { /* already closed */ }
  const out = new Uint8Array(Math.min(received, limit));
  let off = 0;
  for (const c of chunks) {
    if (off >= out.byteLength) break;
    const take = Math.min(c.byteLength, out.byteLength - off);
    out.set(c.subarray(0, take), off);
    off += take;
  }
  return out;
}

