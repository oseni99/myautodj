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
    vm.createContext(world);
    vm.runInContext(source.slice(source.indexOf('const added ='), source.indexOf('let toastTimer')), world);
    vm.runInContext(source.slice(source.indexOf('async function findOnYouTube()'), source.indexOf('async function addFromYouTube')), world);
    await world.findOnYouTube();
    assert.equal(vm.runInContext('added("video")', world), ['downloading', 'submitting'].includes(status));
  });
}
