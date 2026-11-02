const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

function resumePage(storage = new Map()) {
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, { hidden: true, textContent: '' });
    return elements.get(id);
  };
  let interval, click;
  const state = { running: false, current: null };
  const world = {
    $: element, storeKey: key => key, tracks: [{ id: 'song', title: 'Song' }],
    localStorage: {
      getItem: key => storage.get(key) ?? null,
      setItem: (key, value) => storage.set(key, value),
      removeItem: key => storage.delete(key),
    },
    ctx: { currentTime: 30, state: 'suspended', resume: () => new Promise(() => {}) },
    setInterval(fn) { interval = fn; }, mixState: () => state,
    mixDebug: () => ({ plan: [{ t: { id: 'song' } }], ids: ['completed-original', 'song'] }),
    mixResume() { state.running = true; state.current = { t: { id: 'song' } }; state.posAt = () => 30; return true; },
    songName: t => ({ title: t.title }), showTab() {}, toast() {}, clearFirstPlay() {},
    document: { addEventListener(type, fn) { if (type === 'click') click = fn; } },
  };
  world.window = world;
  vm.createContext(world);
  const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
  vm.runInContext(html.slice(html.indexOf('const RESUME ='), html.indexOf('// ---------- refresh ----------')), world);
  return { world, storage, state, element, tick: () => interval(), tap: () => click({ preventDefault() {}, stopPropagation() {} }) };
}

function savedSession() {
  return new Map([['resume', JSON.stringify({ ids: ['song'], id: 'song', pos: 30, paused: false, at: Date.now() })]]);
}

test('clearing a resumed set before its first save tick prevents another resume offer', () => {
  const page = resumePage(savedSession());
  page.world.offerResume();
  assert.equal(page.element('resumeHint').hidden, false);
  page.tap();
  page.state.running = false;
  page.state.current = null;
  page.world.clearMixResume();
  assert.equal(page.storage.has('resume'), false, 'the saved set is removed immediately');
  page.tick();
  const reloaded = resumePage(page.storage);
  reloaded.world.offerResume();
  assert.equal(reloaded.element('resumeHint').hidden, true);
});

test('clearing a saved set dismisses its pending offer even when storage is unavailable', () => {
  const page = resumePage(savedSession());
  page.world.offerResume();
  page.world.localStorage.removeItem = () => { throw new Error('storage blocked'); };
  assert.doesNotThrow(() => page.world.clearMixResume());
  assert.equal(page.element('resumeHint').hidden, true);
  page.tap();
  assert.equal(page.state.running, false);
});

test('saving a set includes completed originals outside the analysed plan', () => {
  const page = resumePage();
  page.world.mixResume();
  page.tick();
  const saved = JSON.parse(page.storage.get('resume'));
  assert.deepEqual(saved.ids, ['completed-original', 'song']);
  assert.equal(saved.id, 'song');
  assert.equal(saved.pos, 30);
});
