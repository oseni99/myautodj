const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

// Runs the Jam tab's join-by-code part of index.html against plain stand-in elements.
function joinBox(found) {
  const elements = new Map();
  const $ = id => {
    if (!elements.has(id)) {
      const classes = new Set();
      elements.set(id, { value: '', hidden: false, disabled: false, textContent: '', dataset: {},
        classList: { toggle: (c, on) => (on ? classes.add(c) : classes.delete(c)), contains: c => classes.has(c) } });
    }
    return elements.get(id);
  };
  const world = {
    $, esc: s => String(s), draw: (el, html) => { el.innerHTML = html; },
    jamName: host => `${host[0].toUpperCase()}${host.slice(1)}'s jam`,
    fetch: async () => ({ ok: found, json: async () => ({ host: 'ada' }) }),
  };
  world.accountFetch ??= (...args) => world.fetch(...args);
  vm.createContext(world);
  const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
  vm.runInContext(html.slice(html.indexOf('// The result stays until you type again'), html.indexOf('let endAsked')), world);
  const type = code => { $('joinCode').value = code; $('joinCode').oninput(); };
  const join = () => $('jamJoin').onsubmit({ preventDefault() {} });
  return { $, type, join };
}

test('a found jam stays open when the keyboard closes', async () => {
  const j = joinBox(true);
  j.$('joinCode').onfocus();
  j.type('WDTQDS');
  assert.equal(j.$('joinCode').value, 'wdtqds', 'typed in capitals, kept in lower case');
  await j.join();
  j.$('joinCode').onblur();  // tapping "Open Ada's jam" closes the keyboard first
  assert.equal(j.$('joinOpen').hidden, false, "Open Ada's jam is still there to tap");
  assert.equal(j.$('joinOpen').textContent, "Open Ada's jam");
  assert.equal(j.$('joinGo').hidden, true);
  j.type('wdtqd');
  assert.equal(j.$('joinOpen').hidden, true, 'changing the code clears the result');
});

test('a wrong code keeps its message until the code changes', async () => {
  const j = joinBox(false);
  j.type('zzzzzz');
  await j.join();
  j.$('joinCode').onblur();
  assert.equal(j.$('joinMsg').hidden, false, 'still readable after the keyboard closes');
  assert.equal(j.$('joinCells').classList.contains('bad'), true);
  j.type('zzzzz');
  assert.equal(j.$('joinMsg').hidden, true);
});

test('codes take only the letters and numbers a code can hold', () => {
  const j = joinBox(true);
  j.type('AB0O1il-9');
  assert.equal(j.$('joinCode').value, 'ab9', 'no 0, o, 1, i, l or symbols');
  assert.equal(j.$('joinGo').disabled, true, 'Join waits for all six');
});
