const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

for (const status of ['removed', 'downloading', 'error', 'submitting']) {
  test(`guest search reconciles a previous Add when it is ${status}`, async () => {
    const source = fs.readFileSync(path.join(__dirname, '..', 'jam.html'), 'utf8');
    const world = {
      asked: new Set(['video']), submitting: new Set(status === 'submitting' ? ['video'] : []),
      state: { downloading: ['downloading', 'error'].includes(status) ? [{ id: 'video', status }] : [] },
      yt: {}, code: 'shared', query: () => 'Song', drawYt() {}, drawLibrary() {},
      fetch: async () => ({ ok: true, json: async () => [{ id: 'video', in_library: false }], headers: { get: () => null } }),
    };
    world.libraryState ??= 'ready'; world.jamState ??= 'ready';
  world.accountFetch ??= (...args) => world.fetch(...args);
  vm.createContext(world);
    vm.runInContext(source.slice(source.indexOf('const added ='), source.indexOf('let toastTimer')), world);
    vm.runInContext(source.slice(source.indexOf('async function findOnYouTube()'), source.indexOf('async function addFromYouTube')), world);
    await world.findOnYouTube();
    assert.equal(vm.runInContext('added("video")', world), ['downloading', 'submitting'].includes(status));
  });
}

for (const outcome of ['http', 'network', 'ended', 'accepted']) {
  test(`guest library Add handles ${outcome}`, async () => {
    const source = fs.readFileSync(path.join(__dirname, '..', 'jam.html'), 'utf8');
    const element = {}, button = { dataset: { lib: 'track' } }, messages = [];
    let ended = 0, refreshed = 0;
    const world = {
      $: () => element, code: 'shared', state: { host: 'Ada' }, jamName: String,
      toast: message => messages.push(message), ended: () => ended++, refresh: () => refreshed++,
      post: async () => {
        if (outcome === 'network') throw new Error('offline');
        return { ok: outcome === 'accepted', status: outcome === 'accepted' ? 200 : 404,
          json: async () => ({ detail: outcome === 'ended' ? 'This jam has ended.' : 'Not Found' }) };
      },
    };
    world.libraryState ??= 'ready'; world.jamState ??= 'ready';
  world.accountFetch ??= (...args) => world.fetch(...args);
  vm.createContext(world);
    vm.runInContext(source.slice(source.indexOf('$("library").onclick'), source.indexOf('// Not while the tab is hidden')), world);
    await element.onclick({ target: { closest: () => button } });
    assert.equal(messages.some(message => message.startsWith('Added')), outcome === 'accepted');
    assert.equal(ended, outcome === 'ended' ? 1 : 0);
    assert.equal(refreshed, outcome === 'accepted' ? 1 : 0);
    if (outcome === 'http' || outcome === 'network') {
      assert.equal(button.disabled, false);
      assert.equal(messages.length, 1);
    }
  });
}
