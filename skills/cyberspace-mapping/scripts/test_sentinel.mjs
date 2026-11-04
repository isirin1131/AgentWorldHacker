// Offline Worker behavior tests; no network, filesystem writes or cloud account.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
const code = await readFile(new URL('./sentinel_worker.js', import.meta.url), 'utf8');
const { default: worker } = await import('data:text/javascript;base64,' + Buffer.from(code).toString('base64'));

class KV {
  data = new Map();
  async get(key) { return this.data.get(key) ?? null; }
  async put(key, value) { this.data.set(key, value); }
}
const env = { TARGETS: new KV(), RESULTS: new KV(), DRIVE_KEY: 'fixture-only' };
const probe = () => new Request('https://fixture.invalid/probe?limit=2', { headers: { 'X-Drive-Key': env.DRIVE_KEY } });
assert.equal((await worker.fetch(new Request('https://fixture.invalid/probe'), env)).status, 404);
assert.equal((await worker.fetch(new Request('https://fixture.invalid/health'), env)).status, 200);
assert.equal((await (await worker.fetch(probe(), env)).json()).probed, 0);
await env.TARGETS.put('targets', JSON.stringify([0, 1, 2].map(i => ({ id: String(i), url: 'https://example.com/' + i,
  extract: [{ name: 'price', re: 'price=(\\d+)' }] }))));
const originalFetch = globalThis.fetch;
const originalNow = Date.now;
let requested = [];
try {
  globalThis.fetch = async url => { requested.push(url); return new Response('price=42', { status: 200 }); };
  assert.equal((await (await worker.fetch(probe(), env)).json()).probed, 2);
  assert.equal(await env.TARGETS.get('cursor'), '1');
  const events = JSON.parse([...env.RESULTS.data.values()][0]);
  assert.equal(events[0].claims.find(c => c.predicate === 'extract:price').value, '42');
  assert.equal(events[0].claims.find(c => c.predicate === 'content_sha256').value.length, 64);
  assert.equal((await (await worker.fetch(probe(), env)).json()).probed, 2);
  assert.deepEqual(requested, ['https://example.com/0', 'https://example.com/1', 'https://example.com/2', 'https://example.com/0']);
  assert.equal(env.RESULTS.data.size, 2); // retained batches

  // Stop at the time boundary and advance only to the completed target.
  let clock = originalNow();
  Date.now = () => clock;
  globalThis.fetch = async () => { clock += 61000; return new Response('done'); };
  const result = await (await worker.fetch(probe(), env)).json();
  assert.equal(result.probed, 1);
  assert.equal(await env.TARGETS.get('cursor'), '1');
} finally {
  globalThis.fetch = originalFetch;
  Date.now = originalNow;
}
console.log('Worker: authentication, empty watchlist, extraction, rotation, retained batches, deadline passed');
