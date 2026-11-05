const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
const settle = () => new Promise(setImmediate);

function page({ incoming = [], tracks = [], running = false, jam = false } = {}) {
  const elements = new Map(), starts = [], messages = [], storage = new Map();
  const state = { running, current: running ? { t: { id: 'playing' } } : null };
  const element = id => {
    if (!elements.has(id)) elements.set(id, {
      id, value: '', dataset: {}, classList: { toggle() {} }, querySelectorAll: () => [],
      click() { this.onclick?.(); },
    });
    return elements.get(id);
  };
  let resumes = 0;
  const ctx = { state: 'suspended', resume() { resumes++; ctx.state = 'running'; return Promise.resolve(); } };
  const world = {
    $: element, window: { jamCode: jam ? 'shared' : '', jamSongs: jam ? [] : null, jamBy: new Map(), jam: { host: 'ann' } },
    ctx, tracks, incoming, excluded: new Set(), seen: new Set(),
    mixState: () => state,
    mixPlaySong(id) { starts.push({ id }); state.running = true; state.current = null; return true; },
    mixPause() {}, tick() { world.drawLibrary(); },
    addIncoming(items) { for (const item of items) if (!world.incoming.some(i => i.id === item.id)) world.incoming.push(item); world.drawLibrary(); },
    saveIncoming() { storage.set('incoming', JSON.stringify(world.incoming)); },
    savePicks() {}, showSetlist() {}, drawSet() {}, refresh() {},
    post: async (_, body) => ({ ok: true, json: async () => ({ ...body, status: 'queued' }) }),
    fetch: async () => ({ ok: true }),
    toast: message => messages.push(message), swipeable() {},
    swipeRow: (list, id, edit, back, row) => row,
    songName: t => ({ title: t.title ?? '', artist: t.artist ?? '' }),
    plannable: t => !!t.analysis?.camelot && t.status !== 'error',
    inMix(t) { world.seen.add(t.id); return !world.excluded.has(t.id); },
    draw: (el, markup) => { el.innerHTML = markup; }, esc: String, plainError: String,
    hostName: String, setTimeout() {}, Date,
  };
  element('mixStop').onclick = () => { state.running = false; state.current = null; };
  element('mixPlay').onclick = () => { state.running = true; };
  world.libraryState ??= 'ready'; world.jamState ??= 'ready';
  world.accountFetch ??= (...args) => world.fetch(...args);
  vm.createContext(world);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'library.js'), 'utf8').split('\n').find(line => line.startsWith('const youtubeIds =')), world);
  const run = code => vm.runInContext(code, world);
  run(html.slice(html.indexOf('let libEditing'), html.indexOf('// ---------- jam ----------')));
  run(html.slice(html.indexOf('$("bPlay").onclick'), html.indexOf('const setOrder =')));
  const event = (selector, dataset) => ({
    prevented: false, preventDefault() { this.prevented = true; },
    target: { closest: candidate => candidate === selector ? { dataset } : null },
  });
  const tap = (id = 'chosen', cancel = false, list = 'onWay') => {
    const e = event('button[data-first-play]', { firstPlay: id, ...(cancel ? { cancel: '' } : {}) });
    element(list).onclick(e);
    return e;
  };
  return { world, state, ctx, starts, messages, storage, run, element, event, tap,
    resumes: () => resumes,
    add: (items = [{ id: 'chosen', title: 'Chosen song' }]) => world.addFromYouTube(items),
    arrive(id = 'chosen', extra = {}) {
      world.tracks.push({ id: `track-${id}`, youtube_id: id, title: `${id} song`, status: 'analysing', url: `/data/${id}/original.opus`, ...extra });
      world.drawLibrary();
    },
  };
}

test('Add stays silent and offers Play beside progress through the original-file handoff', async () => {
  const p = page();
  await p.add();
  assert.equal(p.resumes(), 0);
  assert.equal(p.starts.length, 0);
  assert.match(p.element('onWay').innerHTML, /data-ring="y:chosen"/);
  assert.match(p.element('onWay').innerHTML, />Play when ready<\/button>/);
  p.arrive();
  assert.equal(p.resumes(), 0);
  assert.equal(p.starts.length, 0);
  assert.match(p.element('onWay').innerHTML, /data-ring="t:track-chosen"/);
  assert.match(p.element('onWay').innerHTML, /Your song is ready/);
  assert.match(p.element('onWay').innerHTML, />Play<\/button>/);
});

test('opt-in starts exactly its original once, even if another song arrives first', async () => {
  const p = page();
  await p.add();
  assert.equal(p.tap().prevented, true);
  assert.equal(p.resumes(), 1, 'resume happens during the tap');
  await settle();
  assert.match(p.element('onWay').innerHTML, /Will play when ready/);
  assert.match(p.element('onWay').innerHTML, />Cancel<\/button>/);
  p.arrive('other');
  assert.equal(p.starts.length, 0);
  p.arrive();
  for (let i = 0; i < 5; i++) { p.world.drawLibrary(); p.tap(); }
  assert.deepEqual(p.starts, [{ id: 'track-chosen' }]);
  assert.equal(p.resumes(), 1);
  p.state.current = { t: p.world.tracks[1] };
  p.world.tick();
  assert.doesNotMatch(p.element('onWay').innerHTML, /data-first-play/);
});

test('a ready offer follows its song into Your songs and Play does not tick its label', async () => {
  const p = page();
  await p.add();
  p.arrive('chosen', { status: 'planned', analysis: { camelot: '8A' } });
  p.world.incoming = [];
  p.world.drawLibrary();
  assert.match(p.element('songs').innerHTML, /Your song is ready/);
  assert.equal(p.tap('chosen', false, 'songs').prevented, true);
  await settle();
  assert.equal(p.starts[0].id, 'track-chosen');
});

for (const action of ['Cancel', 'Stop', 'normal Play', 'Remove', 'jam']) {
  test(`${action} invalidates a gesture whose audio resume is still pending`, async () => {
    const p = page();
    await p.add();
    let resume;
    p.ctx.resume = () => new Promise(resolve => { resume = () => { p.ctx.state = 'running'; resolve(); }; });
    p.tap();
    if (action === 'Cancel') p.tap('chosen', true);
    if (action === 'Stop') p.element('bStop').click();
    if (action === 'normal Play') { p.element('bPlay').click(); p.state.running = false; }
    if (action === 'Remove') p.element('onWay').onclick(p.event('button[data-forget]', { forget: 'chosen' }));
    if (action === 'jam') { p.world.window.jamCode = 'shared'; p.world.drawLibrary(); p.world.window.jamCode = ''; }
    resume();
    await settle();
    p.arrive();
    assert.equal(p.starts.length, 0);
    if (action === 'Cancel') assert.match(p.element('onWay').innerHTML, />Play<\/button>/);
  });
}

for (const outcome of ['reject', 'suspended', 'pending']) {
  test(`browser ${outcome} leaves an actionable Play without automatic retries`, async () => {
    const p = page();
    await p.add();
    let attempts = 0;
    p.ctx.resume = () => { attempts++; return outcome === 'reject' ? Promise.reject(new Error('blocked')) : outcome === 'pending' ? new Promise(() => {}) : Promise.resolve(); };
    p.tap();
    await settle();
    p.arrive();
    for (let i = 0; i < 4; i++) p.world.drawLibrary();
    assert.equal(attempts, 1);
    assert.equal(p.starts.length, 0);
    assert.match(p.element('onWay').innerHTML, />Play<\/button>/);
    p.ctx.resume = () => { p.ctx.state = 'running'; return Promise.resolve(); };
    p.tap();
    await settle();
    assert.equal(p.starts[0].id, 'track-chosen');
  });
}

test('an async mixer load failure preserves its message and waits for manual retry', async () => {
  const p = page();
  await p.add();
  p.tap(); await settle(); p.arrive();
  assert.equal(p.starts.length, 1);
  p.state.running = false;
  p.element('mixNow').textContent = "Couldn't load Chosen song. Press Play to try again.";
  for (let i = 0; i < 5; i++) p.world.tick();
  assert.equal(p.starts.length, 1);
  assert.match(p.element('mixNow').textContent, /Couldn't load/);
  assert.match(p.element('onWay').innerHTML, />Play<\/button>/);
  p.tap(); await settle();
  assert.equal(p.starts.length, 2);
});

for (const action of ['delete', 'jam']) {
  test(`${action} cancels a first song still loading without stopping an established mix`, async () => {
    const p = page();
    await p.add(); p.tap(); await settle(); p.arrive();
    assert.equal(p.state.running, true);
    if (action === 'delete') await p.world.deleteSong('track-chosen');
    else { p.world.window.jamCode = 'shared'; p.world.drawLibrary(); }
    assert.equal(p.state.running, false);
    p.world.drawLibrary();
    assert.equal(p.starts.length, 1);
  });
}

test('failed deletion retains the first-song choice', async () => {
  const p = page();
  await p.add(); p.arrive();
  p.world.fetch = async () => ({ ok: false, status: 500, json: async () => ({ detail: 'try later' }) });
  await p.world.deleteSong('track-chosen');
  p.tap(); await settle();
  assert.equal(p.starts.length, 1);
});

test('a failed download disarms consent and Retry restores its first-song offer', async () => {
  const p = page();
  await p.add(); p.tap(); await settle();
  p.run('dl[dlKey("chosen", "")] = { status: "error", error: "offline" }; drawLibrary();');
  assert.match(p.element('onWay').innerHTML, />Retry<\/button>/);
  await p.add();
  assert.match(p.element('onWay').innerHTML, />Play when ready<\/button>/);
  p.arrive();
  assert.equal(p.starts.length, 0);
  assert.match(p.element('onWay').innerHTML, />Play<\/button>/);
});

test('a preparation error disarms consent before a later recovery', async () => {
  const p = page();
  await p.add(); p.tap(); await settle();
  p.arrive('chosen', { status: 'error' });
  assert.equal(p.starts.length, 0);
  p.world.tracks[0].status = 'analysing'; p.world.drawLibrary();
  assert.equal(p.starts.length, 0);
  assert.match(p.element('onWay').innerHTML, />Play<\/button>/);
});

// Offered whenever nothing is playing (the approved plan), never during a mix or a jam; Add itself stays silent.
for (const prior of ['incoming', 'tracks', 'mix', 'jam']) {
  const offered = prior === 'incoming' || prior === 'tracks';
  test(`with an existing ${prior}, Add ${offered ? 'offers Play when ready' : 'offers nothing'} and starts nothing`, async () => {
    const p = page({ incoming: prior === 'incoming' ? [{ id: 'previous' }] : [], tracks: prior === 'tracks' ? [{ id: 'old' }] : [], running: prior === 'mix', jam: prior === 'jam' });
    await p.add();
    assert.equal(p.resumes(), 0);
    assert.equal(p.starts.length, 0);
    assert.equal(p.state.running, prior === 'mix');
    assert.equal(/data-first-play/.test(p.element('onWay').innerHTML), offered);
  });
}

test('a reload with saved incoming songs has no persisted playback consent', async () => {
  const p = page();
  await p.add(); p.tap(); await settle();
  const reloaded = page({ incoming: JSON.parse(JSON.stringify(p.world.incoming)) });
  reloaded.arrive();
  assert.equal(reloaded.starts.length, 0);
  assert.equal(reloaded.resumes(), 0);
  assert.doesNotMatch(reloaded.element('onWay').innerHTML, /data-first-play/);
});

test('if you did not ask, the moment its file is in gets the message bar once, and its Play starts that song', async () => {
  const p = page(), bars = [];
  p.world.toast = (text, action, fn) => bars.push({ text, action, fn });
  await p.add();
  p.arrive();
  p.world.drawLibrary(); p.world.tick();
  assert.deepEqual(bars.map(b => [b.text, b.action]), [['chosen song is ready', 'Play']], 'once, with Play');
  assert.equal(p.starts.length, 0, 'nothing plays on its own');
  bars[0].fn();  // the tap on the bar's Play
  assert.equal(p.resumes(), 1, 'the sound is allowed inside that tap');
  await settle();
  assert.deepEqual(p.starts, [{ id: 'track-chosen' }]);
});

test('during a mix, a waiting song says it joins the set, with no button', async () => {
  const p = page({ running: true });
  await p.add();
  assert.match(p.element('onWay').innerHTML, /Joins the set when it can play/);
  assert.doesNotMatch(p.element('onWay').innerHTML, /data-first-play/);
});

for (const state of ['loading', 'failed']) {
  test(`library ${state} ignores Add and first-song playback requests`, async () => {
    const p = page();
    let requests = 0;
    p.world.post = async () => { requests++; return { ok: true }; };
    p.world.libraryState = state;
    await p.add();
    p.run('armFirstPlay()');
    assert.equal(requests, 0);
    assert.equal(p.world.incoming.length, 0);
    assert.equal(p.resumes(), 0);
    assert.equal(p.starts.length, 0);
  });
}

test('a first-song offer follows an alias through preparing and ready rows', async () => {
  const p = page();
  await p.add();
  p.arrive('canonical', { youtube_ids: ['chosen', 'canonical'] });
  assert.doesNotMatch(p.element('onWay').innerHTML, /data-ring="y:chosen"/, 'one preparing row for the shared track');
  assert.match(p.element('onWay').innerHTML, /Your song is ready/);
  assert.match(p.element('onWay').innerHTML, /data-first-play="chosen"/);
  Object.assign(p.world.tracks[0], { status: 'ready', analysis: { camelot: '8A' } });
  p.world.incoming = [];
  p.world.drawLibrary();
  assert.match(p.element('songs').innerHTML, /data-first-play="chosen"/);
  p.tap('chosen', false, 'songs');
  await settle();
  assert.deepEqual(p.starts, [{ id: 'track-canonical' }]);
});

test('deleting an aliased track cancels its armed first-song choice', async () => {
  const p = page();
  await p.add();
  p.tap(); await settle();
  p.arrive('canonical', { youtube_ids: ['chosen', 'canonical'] });
  assert.equal(p.state.running, true);
  await p.world.deleteSong('track-canonical');
  assert.equal(p.state.running, false);
  assert.equal(p.run('firstPlay'), null);
  assert.equal(p.world.incoming.length, 0);
});
