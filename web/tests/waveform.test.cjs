const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const settle = async () => { for (let i = 0; i < 4; i++) await new Promise(setImmediate); };

function waveform() {
  const elements = new Map(), pending = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, {
      style: {}, children: [],
      set innerHTML(html) {
        this.children = [...html.matchAll(/<i style="([^"]*)"><\/i>/g)].map(([, style]) => {
          const bar = { style, on: false };
          bar.classList = { toggle(name, on) { bar.on = on; } };
          return bar;
        });
      },
    });
    return elements.get(id);
  };
  const world = {
    API: '', $: element,
    fetch: url => new Promise((resolve, reject) => pending.set(url.split('/').at(-2), { resolve, reject })),
  };
  world.accountFetch ??= (...args) => world.fetch(...args);
  vm.createContext(world);
  const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
  vm.runInContext(html.slice(html.indexOf('const BARS ='), html.indexOf('// Four times a second:')), world);
  const draw = (a = 'a', b = 'b') => world.drawWave({
    next: { B: { t: { id: b }, s: { entry: 10 } }, end: 84 }, posAt: (deck, time) => time,
  }, { t: { id: a } }, 120, .25, .5);
  return {
    element, draw,
    resolve: (id, level) => pending.get(id).resolve({ ok: true, json: async () => ({ duration: 120, peaks: [level] }) }),
    reject: id => pending.get(id).reject(new Error('offline')),
  };
}

test('both waveform lanes show fallback bars while peaks are pending', () => {
  const p = waveform();
  p.draw();
  assert.equal(p.element('waveA').children.length, 57);
  assert.equal(p.element('waveB').children.length, 29);
  assert(p.element('waveA').children.every(bar => /height: 30%/.test(bar.style)));
  assert.equal(p.element('waveA').children.filter(bar => bar.on).length, 14);
  assert(p.element('waveB').children.every(bar => /height: 30%/.test(bar.style) && /opacity:/.test(bar.style)));
});

test('late peaks cannot replace another song and current peaks replace placeholders', async () => {
  const p = waveform();
  p.draw();
  p.draw('c', 'd');
  p.resolve('a', 1); p.resolve('b', 1);
  await settle();
  assert(p.element('waveA').children.length > 0);
  assert(p.element('waveA').children.every(bar => /height: 30%/.test(bar.style)));
  assert(p.element('waveB').children.every(bar => /height: 30%/.test(bar.style)));
  p.resolve('c', .4); p.resolve('d', .6);
  await settle();
  assert(p.element('waveA').children.every(bar => /height: 40%/.test(bar.style)));
  assert(p.element('waveB').children.every(bar => /height: 60%/.test(bar.style)));
});

test('failed peaks requests retain fallback bars in both lanes', async () => {
  const p = waveform();
  p.draw();
  p.reject('a'); p.reject('b');
  await settle();
  assert.equal(p.element('waveA').children.length, 57);
  assert.equal(p.element('waveB').children.length, 29);
  assert(p.element('waveA').children.every(bar => /height: 30%/.test(bar.style)));
  assert(p.element('waveB').children.every(bar => /height: 30%/.test(bar.style)));
});
