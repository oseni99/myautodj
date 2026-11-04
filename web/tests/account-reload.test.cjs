const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

function page({ name = 'ann', owner = 'ann', status = 200 } = {}) {
  const storage = new Map([[name ? `edge1:${name}:incoming` : 'incoming', JSON.stringify([{ id: 'queued' }])]]);
  const navigation = [], writes = [];
  let parsed = 0;
  const world = {
    AudioContext: function () {}, navigator: {}, window: {},
    document: { cookie: name ? `mydj_name=${name}` : '', addEventListener() {} },
    localStorage: { getItem: key => storage.get(key), removeItem: key => storage.delete(key), setItem: (key, value) => { writes.push(key); storage.set(key, value); } },
    location: { reload: () => navigation.push('reload'), replace: url => navigation.push(url) },
    setInterval() {}, setTimeout, clearTimeout, AbortController,
    fetch: async url => url === '/api/me' ? { ok: true, json: async () => ({ name: name || null }) } : url === '/api/tracks' ? {
      status, ok: status === 200, headers: { get: key => key.toLowerCase() === 'x-mydj-user' ? owner : null },
      json: async () => { parsed++; return [{ id: 'new', youtube_id: 'queued', analysis: { camelot: '8A' } }]; },
    } : { ok: true, headers: { get: () => name }, json: async () => null },
  };
  vm.createContext(world);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'library.js'), 'utf8'), world);
  const run = code => vm.runInContext(code, world);
  run('tracks = [{ id: "old" }]');
  return { world, run, navigation, writes, parsed: () => parsed };
}

for (const cookie of ['mydj_name=bob', '']) {
  test(`same account does not reload when readable cookie becomes ${cookie || 'empty'}`, async () => {
    const p = page();
    p.world.document.cookie = cookie;
    assert.equal(await p.world.loadTracks(), true);
    assert.deepEqual(p.navigation, []);
    assert.equal(p.run('tracks[0].id'), 'new');
    assert.equal(p.run('incoming.length'), 0);
    assert(p.writes.includes('edge1:ann:picked'));
  });
}

test('a confirmed account change reloads before adopting songs or saving the old queue', async () => {
  const p = page({ owner: 'bob' });
  assert.equal(await p.world.loadTracks(), false);
  assert.deepEqual(p.navigation, ['reload']);
  assert.equal(p.run('tracks[0].id'), 'old');
  assert.equal(p.run('incoming.length'), 1);
  assert.equal(p.parsed(), 0);
  assert.deepEqual(p.writes, []);
});

test('local mode accepts an explicitly empty account identity', async () => {
  const p = page({ name: '', owner: '' });
  assert.equal(await p.world.loadTracks(), true);
  assert.deepEqual(p.navigation, []);
  assert.equal(p.run('tracks[0].id'), 'new');
});

for (const [label, options, navigation] of [
  ['signed out', { status: 401 }, ['/login']],
  ['server error', { status: 503 }, []],
  ['missing identity', { owner: null }, []],
]) {
  test(`${label} preserves songs and saved selections`, async () => {
    const p = page(options);
    assert.equal(await p.world.loadTracks(), false);
    assert.deepEqual(p.navigation, navigation);
    assert.equal(p.run('tracks[0].id'), 'old');
    assert.equal(p.run('incoming.length'), 1);
    assert.equal(p.parsed(), 0);
    assert.deepEqual(p.writes, []);
  });
}
