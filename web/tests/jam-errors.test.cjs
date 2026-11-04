const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

function jamLoader(fetch) {
  const jam = { code: 'shared', tracks: [{ id: 'song' }], songs: [{ id: 'song', by: 'Ada' }], now: null };
  const redirects = [];
  const world = { window: { jam, jamCode: jam.code, jamSongs: jam.tracks, jamBy: new Map([['song', 'Ada']]) },
    AudioContext: function () {}, navigator: {}, localStorage: { getItem() {} },
    document: { addEventListener() {} }, setInterval() {}, setTimeout, clearTimeout, AbortController,
    location: { replace: url => redirects.push(url), reload: () => redirects.push('reload') },
    fetch: async url => url === '/api/me' ? { ok: true, json: async () => ({ name: 'ann' }) }
      : url === '/api/tracks' ? { ok: true, headers: { get: () => 'ann' }, json: async () => [] }
      : url === '/api/library/start' ? { ok: true } : (() => Promise.resolve(fetch()).then(r => ({ ...r, headers: { get: () => 'ann' } })))() };
  world.accountFetch ??= (...args) => world.fetch(...args);
  vm.createContext(world);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'library.js'), 'utf8'), world);
  return { world: { ...world, loadJam: world.loadTracks }, jam, redirects };
}

for (const failure of ['http', 'network', 'json']) {
  test(`jam refresh preserves the current destination after ${failure} failure`, async () => {
    const p = jamLoader(async () => {
      if (failure === 'network') throw new Error('offline');
      return { ok: failure !== 'http', status: failure === 'http' ? 500 : 200,
        json: async () => { if (failure === 'json') throw new Error('bad JSON'); return null; } };
    });
    await p.world.loadJam();
    assert.equal(p.world.window.jam, p.jam);
    assert.equal(p.world.window.jamCode, 'shared');
    assert.equal(p.world.window.jamSongs, p.jam.tracks);
    assert.equal(p.world.window.jamBy.get('song'), 'Ada');
    assert.deepEqual(p.redirects, []);
  });
}

test('a successful null jam response clears the previous jam', async () => {
  const p = jamLoader(async () => ({ ok: true, status: 200, json: async () => null }));
  await p.world.loadJam();
  assert.equal(p.world.window.jam, null);
  assert.equal(p.world.window.jamCode, undefined);
  assert.equal(p.world.window.jamSongs, null);
  assert.equal(p.world.window.jamBy.size, 0);
});

test('jam refresh sends a signed-out page to sign-in', async () => {
  const p = jamLoader(async () => ({ ok: false, status: 401 }));
  await p.world.loadJam();
  assert.deepEqual(p.redirects, ['/login']);
  assert.equal(p.world.window.jamCode, 'shared');
});

test('a signed-in 403 preserves the existing jam instead of assuming local mode', async () => {
  const p = jamLoader(async () => ({ ok: false, status: 403 }));
  await p.world.loadJam();
  assert.deepEqual(p.redirects, []);
  assert.equal(p.world.window.jam, p.jam);
  assert.equal(p.world.window.jamCode, 'shared');
});

for (const outcome of ['http', 'network', 'accepted']) {
  test(`End jam handles ${outcome} without false confirmation`, async () => {
    const elements = new Map(), messages = [];
    let refreshed = 0;
    const world = { $: id => { if (!elements.has(id)) elements.set(id, { classList: { add() {}, remove() {} } }); return elements.get(id); },
      mixState: () => ({ running: false }), window: { jamCode: 'shared' }, setTimeout() {},
      toast: text => messages.push(text), refresh: () => refreshed++,
      fetch: async () => { if (outcome === 'network') throw new Error('offline');
        return { ok: outcome === 'accepted', status: outcome === 'accepted' ? 200 : 500, json: async () => ({ detail: 'Storage unavailable.' }) }; } };
    world.accountFetch ??= (...args) => world.fetch(...args);
  vm.createContext(world);
    const source = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
    vm.runInContext(source.slice(source.indexOf('let endAsked ='), source.indexOf('$("jamShare").onclick')), world);
    await elements.get('jamEnd').onclick();
    await elements.get('jamEnd').onclick();
    assert.equal(messages.some(text => text.startsWith('Jam ended.')), outcome === 'accepted');
    assert.equal(refreshed, outcome === 'accepted' ? 1 : 0);
    if (outcome !== 'accepted') {
      assert.equal(messages.length, 1);
      assert.equal(world.window.jamCode, 'shared');
      if (outcome === 'http') assert.equal(messages[0], 'Storage unavailable.');
    }
  });
}
