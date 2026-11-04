const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

function searchPage(file) {
  const pending = [], elements = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, { value: '', innerHTML: '', querySelectorAll: () => [] });
    return elements.get(id);
  };
  let q = '';
  const world = {
    window: {}, document: { getElementById: element }, esc: String, fmt: String, setInterval() {},
    query: () => q, isLink: () => false, drawLibrary() {}, drawYt() {}, code: 'shared', asked: new Set(), submitting: new Set(), state: { downloading: [] }, yt: {}, dl: {}, dlKey: id => id,
    fetch: () => new Promise((resolve, reject) => pending.push({ resolve, reject })),
  };
  world.libraryState ??= 'ready'; world.jamState ??= 'ready';
  world.accountFetch ??= (...args) => world.fetch(...args);
  vm.createContext(world);
  const source = fs.readFileSync(path.join(__dirname, '..', file), 'utf8');
  if (file === 'youtube.js') vm.runInContext(source, world);
  else vm.runInContext(source.slice(source.indexOf('async function findOnYouTube()'), source.indexOf('async function addFromYouTube')), world);
  return {
    world, pending,
    search(value) { q = value; element('ytQ').value = value; return file === 'youtube.js' ? element('ytForm').onsubmit({ preventDefault() {} }) : world.findOnYouTube(); },
    results() { return file === 'youtube.js' ? element('ytResults').innerHTML : JSON.stringify(world.yt.results); },
  };
}
const response = title => ({ ok: true, json: async () => [{ id: title, title, labels: [] }], headers: { get: () => null } });

for (const file of ['index.html', 'jam.html']) {
  for (const capped of [true, false]) {
    test(`${file} ${capped ? 'warns about' : 'does not invent'} a truncated playlist`, async () => {
      const p = searchPage(file), loading = p.search('playlist');
      p.pending[0].resolve({ ...response('song'), headers: { get: () => JSON.stringify({
        source: 'Spotify', playlist: 'My songs', matched: 100, found: 100, capped,
      }) } });
      await loading;
      assert.equal(/cut short/.test(p.world.yt.note), capped);
      if (capped) assert.match(p.world.yt.note, /at most 100 songs/);
    });
  }
}

for (const file of ['index.html', 'jam.html', 'youtube.js']) {
  for (const outcome of ['success', 'http error', 'network error']) {
    test(`${file} ignores an older search ${outcome} after the newer search finishes`, async () => {
      const p = searchPage(file), old = p.search('old'), latest = p.search('latest');
      p.pending[1].resolve(response('latest'));
      await latest;
      if (outcome === 'success') p.pending[0].resolve(response('old'));
      else if (outcome === 'http error') p.pending[0].resolve({ ok: false, json: async () => ({ detail: 'old failure' }) });
      else p.pending[0].reject(new Error('old failure'));
      await old;
      assert.match(p.results(), /latest/);
      assert.doesNotMatch(p.results(), /old/);
      if (file !== 'youtube.js') assert.equal(p.world.yt.note, '');
    });
  }
}

for (const file of ['index.html', 'jam.html']) {
  test(`${file} keeps the latest search busy when an older request completes`, async () => {
    const p = searchPage(file), old = p.search('old'), latest = p.search('latest');
    p.pending[0].resolve(response('old'));
    await old;
    assert.equal(p.world.yt.busy, true);
    p.pending[1].resolve(response('latest'));
    await latest;
    assert.equal(p.world.yt.busy, false);
  });
}

for (const outcome of ['http', 'network', 'accepted']) {
  test(`guest Add handles ${outcome} responses`, async () => {
    const source = fs.readFileSync(path.join(__dirname, '..', 'jam.html'), 'utf8');
    const messages = [], world = {
      asked: new Set(), submitting: new Set(), code: 'shared', state: { host: 'ann' }, drawYt() {}, refresh() {}, ended() {},
      jamName: String, toast: message => messages.push(message),
      post: async () => { if (outcome === 'network') throw new Error('offline'); return { ok: outcome === 'accepted', status: outcome === 'accepted' ? 200 : 500, json: async () => ({ detail: 'Try again' }) }; },
    };
    world.libraryState ??= 'ready'; world.jamState ??= 'ready';
  world.accountFetch ??= (...args) => world.fetch(...args);
  vm.createContext(world);
    vm.runInContext(source.slice(source.indexOf('async function addFromYouTube'), source.indexOf('$("q").oninput')), world);
    await world.addFromYouTube([{ id: 'video', title: 'Song' }]);
    assert.equal(world.asked.has('video'), outcome === 'accepted');
    assert.equal(messages.length, 1);
    if (outcome === 'accepted') assert.match(messages[0], /Added to/);
    else assert.doesNotMatch(messages[0], /Added to/);
  });
}
