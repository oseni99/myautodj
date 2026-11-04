const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
for (const file of ['index.html', 'bench.html']) {
  for (const outcome of ['ok', 'service-error', 'network-error']) test(`${file} logout handles ${outcome}`, async () => {
    const navigation = [], messages = [], element = {};
    const world = { API: '', $: () => element, toast: text => messages.push(text), alert: text => messages.push(text),
      location: { replace: path => navigation.push(path) },
      fetch: async () => { if (outcome === 'network-error') throw new Error(); return { ok: outcome === 'ok' }; },
      esc: String, document: { getElementById: () => ({ querySelector: () => element }) },
      identityReady: Promise.resolve({ name: 'ann' }),
    };
    world.window = world;
    const html = fs.readFileSync(path.join(__dirname, '..', file), 'utf8');
    const code = file === 'index.html'
      ? html.slice(html.indexOf('$("logout").onclick'), html.indexOf('// ---------- mix ----------'))
      : html.slice(html.indexOf('window.showIdentity ='), html.indexOf('// ---------- upload & list ----------'));
    vm.createContext(world); vm.runInContext(code, world);
    await new Promise(setImmediate);
    await element.onclick({ preventDefault() {} });
    assert.deepEqual(navigation, outcome === 'ok' ? ['/login'] : []);
    assert.equal(messages.length, outcome === 'ok' ? 0 : 1);
  });
}
