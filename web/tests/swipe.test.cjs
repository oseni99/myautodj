const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

// Runs index.html's swipe code against one stand-in row, with a clock the test moves by hand,
// so a flick's speed is exact.
function row({ commit, flick }) {
  const listeners = {}, acted = [], clock = { t: 0 };
  const button = { tabIndex: -1 };
  const front = {
    dataset: { id: 'song' }, style: { transform: '' },
    classList: { add() {}, remove() {} },
    closest: sel => (sel === '.swipe-front' ? front : null),
    setPointerCapture() {},
    previousElementSibling: { querySelector: () => button },
  };
  const list = {
    id: 'list', classList: { contains: () => false },
    querySelector: () => front,
    addEventListener: (type, fn) => { listeners[type] = fn; },
  };
  const world = { performance: { now: () => clock.t }, setTimeout: fn => fn() };
  vm.createContext(world);
  const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
  vm.runInContext(html.slice(html.indexOf('// ---------- swipe ----------'), html.indexOf('const STAGE')), world);
  world.swipeable(list, { commit, flick, act: id => acted.push(id) });
  // Drag left by `px` (and down by `dy`) over `ms`, in six moves, then let go.
  const swipe = (px, ms, dy = 0) => {
    const at = k => ({ target: front, clientX: 300 - px * k / 6, clientY: 20 + dy * k / 6, pointerId: 1 });
    listeners.pointerdown(at(0));
    for (let k = 1; k <= 6; k++) { clock.t += ms / 6; listeners.pointermove(at(k)); }
    listeners.pointerup(at(6));
  };
  return { swipe, acted, front, button };
}

const LIBRARY = { commit: 260, flick: false }, SET = { commit: 130, flick: true };

test('in the Library a flick only opens Delete', () => {
  const r = row(LIBRARY);
  r.swipe(70, 50);  // 1.4 px/ms: a fast flick
  assert.deepEqual(r.acted, [], 'nothing deleted');
  assert.equal(r.front.style.transform, 'translateX(-104px)', 'the Delete button shows');
  assert.equal(r.button.tabIndex, 0, 'and can be reached with the keyboard');
});

test('in the Library only a long swipe deletes straight away', () => {
  const r = row(LIBRARY);
  r.swipe(200, 300);
  assert.deepEqual(r.acted, [], '200 px is not enough');
  const s = row(LIBRARY);
  s.swipe(300, 400);
  assert.deepEqual(s.acted, ['song'], 'past 260 px deletes');
});

test('a short swipe snaps back', () => {
  const r = row(LIBRARY);
  r.swipe(30, 400);
  assert.deepEqual(r.acted, []);
  assert.equal(r.front.style.transform, '');
  assert.equal(r.button.tabIndex, -1);
});

test('in Set a flick takes the song out, a slow drag only opens the button', () => {
  const fast = row(SET);
  fast.swipe(70, 50);
  assert.deepEqual(fast.acted, ['song'], 'taking out can be undone, so a flick does it');
  const slow = row(SET);
  slow.swipe(80, 600);  // 0.13 px/ms: the speed that used to take songs out by accident
  assert.deepEqual(slow.acted, []);
  assert.equal(slow.front.style.transform, 'translateX(-104px)');
});

test('a mostly vertical drag is a scroll, not a swipe', () => {
  const r = row(LIBRARY);
  r.swipe(300, 300, 400);  // 300 px left but 400 px down: the page scrolls
  assert.deepEqual(r.acted, [], 'nothing deleted while scrolling the list');
  assert.equal(r.front.style.transform, '');
});
