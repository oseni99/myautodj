const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

function searchBox() {
  const elements = new Map(), polls = [], downloads = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, {
      value: 'song', innerHTML: '',
      querySelectorAll() {
        return [...this.innerHTML.matchAll(/data-add="([^"]+)"/g)].map(m => ({ dataset: { add: m[1] }, set onclick(fn) { this.click = fn; element('ytResults').add = fn; } }));
      },
    });
    return elements.get(id);
  };
  let tick;
  const world = {
    document: { getElementById: element }, window: {}, esc: String, fmt: String,
    setInterval(fn) { tick = fn; },
    fetch: async (url, options) => {
      if (options?.method === 'POST') {
        const body = JSON.parse(options.body), s = { ...body, status: 'queued' };
        downloads.set(body.jam, s);
        return { ok: true, json: async () => structuredClone(s) };
      }
      if (url.startsWith('/api/youtube/downloads')) {
        const jam = new URL(url, 'https://test').searchParams.get('jam');
        polls.push(jam);
        return { json: async () => downloads.has(jam) ? [structuredClone(downloads.get(jam))] : [] };
      }
      return { ok: true, json: async () => [{ id: 'video', title: 'Song', labels: [], in_library: false }], headers: { get: () => null } };
    },
  };
  world.accountFetch = (...args) => world.fetch(...args);
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, '..', 'youtube.js'), 'utf8'), world);
  return { world, downloads, polls, tick: () => tick(), search: () => element('ytForm').onsubmit({ preventDefault() {} }), add: () => element('ytResults').add(), html: () => element('ytResults').innerHTML };
}

test('library and jam downloads of one video keep separate progress and both destinations are polled', async () => {
  const box = searchBox();
  await box.search();
  await box.add();
  box.world.window.jamCode = 'shared';
  await box.search();
  assert.match(box.html(), /data-add="video"/);
  await box.add();
  box.downloads.get('').status = 'done';
  box.downloads.get('shared').status = 'downloading';
  box.downloads.get('shared').progress = .5;
  await box.tick();
  assert.deepEqual(box.polls, ['', 'shared']);
  assert.match(box.html(), /Downloading 50%/);
  assert.doesNotMatch(box.html(), /In the jam/);
  box.world.window.jamCode = '';
  await box.search();
  assert.match(box.html(), /data-add="video"/);
});

test('a download request rejected by storage keeps an actionable Retry button', async () => {
  const box = searchBox();
  await box.search();
  box.world.accountFetch = async () => ({ ok: false, json: async () => ({ detail: "Couldn't save the download request. Please retry." }) });
  await box.add();
  assert.match(box.html(), /Retry/);
  assert.match(box.html(), /Couldn't save/);
  await box.tick();
  assert.deepEqual(box.polls, [], 'a rejected request must not become unrecognized pending state');
});

for (const jam of ['', 'shared']) {
  test(`missing ${jam || 'library'} progress becomes retryable after a suspended tab returns`, async () => {
    const box = searchBox();
    box.world.window.jamCode = jam;
    await box.search();
    await box.add();
    box.downloads.clear();
    await box.tick();
    assert.match(box.html(), /data-add="video"/);
    assert.match(box.html(), /Retry/);
  });
}

test('a missing progress response cannot overwrite an Add completed while polling', async () => {
  const box = searchBox();
  await box.search();
  await box.add();
  const fetch = box.world.accountFetch;
  let finish;
  box.world.accountFetch = (url, options) => url.startsWith('/api/youtube/downloads')
    ? new Promise(resolve => { finish = () => resolve({ json: async () => [] }); }) : fetch(url, options);
  const polling = box.tick();
  await box.add();
  finish();
  await polling;
  assert.match(box.html(), /Queued/);
  assert.doesNotMatch(box.html(), /Retry/);
});

test('connection startup errors ask for retry without claiming the video was removed', () => {
  const world = {};
  vm.createContext(world);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'names.js'), 'utf8'), world);
  const message = vm.runInContext('plainError("The home download connection is unavailable.")', world);
  assert.match(message, /Try again/);
  assert.doesNotMatch(message, /no longer on YouTube/);
});
