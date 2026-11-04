const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

function removal({ remove = 'accepted', undo = 'accepted', refreshFails = false } = {}) {
  const classes = new Set(), messages = [], calls = [], list = { dataset: { html: 'saved' } };
  let timer, refreshed = 0, drawn = 0;
  const response = outcome => {
    if (outcome === 'network') throw new TypeError('Failed to fetch');
    return { ok: outcome === 'accepted', json: async () => ({ detail: 'Storage unavailable.' }) };
  };
  const world = {
    tracks: [{ id: 'song', title: 'Song' }], window: { jamCode: 'shared', jam: { host: 'ada' } }, me: 'ada',
    songName: t => ({ title: t.title }), jamName: host => `${host}'s jam`, $: () => list,
    setTimeout: fn => { timer = fn; }, toast: (text, action, fn) => messages.push({ text, action, fn }),
    fetch: async (url, options) => { calls.push([url, options.method]); return response(remove); },
    post: async url => { calls.push([url, 'POST']); return response(undo); },
    refresh: async () => { refreshed++; if (refreshFails) throw new Error('refresh offline'); },
    drawSet: () => drawn++,
  };
  world.libraryState ??= 'ready'; world.jamState ??= 'ready';
  world.accountFetch ??= (...args) => world.fetch(...args);
  vm.createContext(world);
  const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
  vm.runInContext(html.slice(html.indexOf('function takeOut('), html.indexOf('// ---------- library ----------')), world);
  world.takeOut('song', { classList: { add: name => classes.add(name), remove: name => classes.delete(name) } });
  return { run: () => timer(), classes, messages, calls, list, refreshed: () => refreshed, drawn: () => drawn };
}

for (const outcome of ['network', 'http']) {
  test(`jam removal recovers its hidden row after ${outcome} failure`, async () => {
    const p = removal({ remove: outcome });
    assert(p.classes.has('gone'));
    await p.run();
    assert(!p.classes.has('gone'));
    assert.equal(p.list.dataset.html, '');
    assert.equal(p.refreshed(), 1);
    assert.equal(p.messages.length, 1);
    assert.match(p.messages[0].text, outcome === 'http' ? /Storage unavailable/ : /Couldn't reach mydj/);
    assert.equal(p.messages[0].action, undefined);
  });
}

for (const outcome of ['network', 'http', 'accepted']) {
  test(`Undo handles ${outcome} and refreshes the jam`, async () => {
    const p = removal({ undo: outcome });
    await p.run();
    assert.match(p.messages[0].text, /is out of/);
    await p.messages[0].fn();
    assert.deepEqual(p.calls, [['/api/jams/shared/songs/song', 'DELETE'], ['/api/jams/shared/songs/song/back', 'POST']]);
    assert.equal(p.refreshed(), 2);
    if (outcome !== 'accepted') assert.match(p.messages[1].text, outcome === 'http' ? /Storage unavailable/ : /Couldn't reach mydj/);
    else assert.equal(p.messages.length, 1);
  });
}

test('a failed refresh after removal does not leave a hidden row or reject the timer', async () => {
  const p = removal({ refreshFails: true });
  await p.run();
  assert(!p.classes.has('gone'));
  assert.equal(p.list.dataset.html, '');
  assert.equal(p.drawn(), 1);
  assert(p.messages.some(m => /Couldn't refresh/.test(m.text)));
});
