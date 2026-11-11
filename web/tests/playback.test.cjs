const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const STEMS = ['drums', 'bass', 'other', 'vocals'];
const settle = async () => { for (let i = 0; i < 12; i++) await new Promise(setImmediate); };

function song(id) {
  return {
    id, title: `${id}.flac`, status: 'ready', stem_seconds: 120, url: `/data/${id}/original.opus`,
    stems: Object.fromEntries(STEMS.map(stem => [stem, `/data/${id}/${stem}.flac`])),
    analysis: {
      duration: 120, bpm: 120, camelot: '8A', lufs: -12, true_peak: -6,
      genre_guess: 'afrobeats', groove: true, drums_db: -20,
      beats: Array.from({ length: 241 }, (_, i) => i / 2),
      downbeats: Array.from({ length: 61 }, (_, i) => i * 2),
      phrases: Array.from({ length: 8 }, (_, i) => ({ start: i * 16, energy: 1 })),
    },
  };
}

function player(songs, { loading = false, beats = false } = {}) {
  const elements = new Map(), intervals = [], sources = [], nodes = [];
  const element = id => {
    if (!elements.has(id)) elements.set(id, {
      value: '', checked: false, children: [], style: {}, disabled: false,
      add() {}, querySelector() { return { innerHTML: '' }; },
    });
    return elements.get(id);
  };
  const param = () => ({
    value: 0, ramps: [],
    setValueAtTime(value) { this.value = value; },
    linearRampToValueAtTime(value, time) { this.ramps.push({ value, time }); this.value = value; },
    exponentialRampToValueAtTime() {}, cancelScheduledValues() {},
  });
  const node = () => {
    const n = {
      gain: param(), frequency: param(), Q: param(), threshold: param(), ratio: param(),
      knee: param(), attack: param(), release: param(), connections: [],
      connect(target) { this.connections.push(target); return target; },
      disconnect() { this.connections = []; },
    };
    nodes.push(n);
    return n;
  };
  const source = () => {
    const s = Object.assign(node(), {
      start(...args) { this.started = args; },
      stop(time = 0) { this.stopped = time; },
    });
    sources.push(s);
    return s;
  };
  const buffer = { duration: 120, sampleRate: 100, getChannelData: () => new Float32Array(12000) };
  const ctx = {
    currentTime: 0, sampleRate: 100, destination: node(),
    createDynamicsCompressor: node, createWaveShaper: node, createGain: node,
    createBiquadFilter: node, createDelay: () => Object.assign(node(), { delayTime: param() }),
    createBufferSource: source, createOscillator: source,
    createBuffer: (channels, frames, sr) => ({ duration: frames / sr, sampleRate: sr, getChannelData: () => new Float32Array(frames) }),
    decodeAudioData: async () => buffer, resume() {}, suspend() {},
  };
  let release;
  const loaded = loading ? new Promise(resolve => { release = resolve; }) : Promise.resolve();
  const world = {
    ctx, STEMS, tracks: songs, seen: new Set(songs.map(s => s.id)), excluded: new Set(),
    plannable: t => t.status === 'ready', esc: String, fmt: String,
    document: { getElementById: element, addEventListener() {} },
    localStorage: { getItem: key => key === 'beatLayer' ? JSON.stringify({ on: beats, amount: 50 }) : null, setItem() {} },
    Option: function () {},
    setInterval(fn, ms) { intervals.push({ fn, ms }); }, setTimeout() {}, clearTimeout() {},
    fetch: async url => {
      if (url.startsWith('/data/')) await loaded;
      return { ok: true, arrayBuffer: async () => new ArrayBuffer(0), json: async () => ({}) };
    },
  };
  world.window = world;
  vm.createContext(world);
  for (const file of ['order.js', 'mix.js', 'beats.js'])
    vm.runInContext(fs.readFileSync(path.join(__dirname, '..', file), 'utf8'), world, { filename: file });
  return { world, ctx, element, sources, nodes, release, tick: ms => intervals.filter(i => i.ms === ms).forEach(i => i.fn()) };
}

test('a failed next-song preload is retried after the connection recovers', async () => {
  const p = player([song('a'), song('b')]), fetch = p.world.fetch;
  let attempts = 0, online = false;
  p.world.fetch = async (url, options) => {
    if (url === '/data/b/drums.flac') { attempts++; if (!online) throw new Error('temporary outage'); }
    return fetch(url, options);
  };
  p.element('mixPlay').onclick();
  await settle();
  const before = attempts;
  assert(before > 0);
  online = true;
  const st = p.world.mixState();
  p.ctx.currentTime = st.timeAt(st.current, st.current.s.end) + 0.01;
  p.tick(50);
  await settle();
  assert(attempts > before);
  assert.equal(p.world.mixState().current?.t.id, 'b');
  assert.equal(p.world.mixState().running, true);
});

test('Play rebuilds missing rendered stems and shares each render request with preloading', async () => {
  const a = song('a'), b = song('b');
  b.analysis.bpm = 125;
  const p = player([a, b]), fetch = p.world.fetch, missing = new Set();
  let renders = 0;
  p.world.fetch = async (url, options) => {
    if (url.endsWith('/render')) {
      const generation = ++renders, { start, end } = JSON.parse(options.body);
      return { ok: true, json: async () => ({
        stems: Object.fromEntries(STEMS.map(stem => [stem, `/rendered/${generation}/${stem}`])),
        map: [[0, start], [end - start, end]],
      }) };
    }
    if (url.startsWith('/rendered/')) {
      const generation = Number(url.split('/')[2]);
      return { arrayBuffer: async () => {
        if (missing.has(generation)) throw new Error('render file expired');
        return new ArrayBuffer(0);
      } };
    }
    return fetch(url, options);
  };
  p.element('mixPlay').onclick();
  await settle();
  assert.equal(renders, 2, 'preloading and playback share one request per song');
  assert.equal(p.world.mixState().next.B.t.id, 'b');
  missing.add(2);
  p.element('mixPlay').onclick();
  await settle();
  p.element('mixPlay').onclick();
  await settle();
  assert.equal(renders, 3, 'retry asks the backend to rebuild the missing render');
  assert.equal(p.world.mixState().next.B.t.id, 'b');
});

test('a song becoming ready during first load joins the playing plan', async () => {
  const a = song('a'), b = song('b'), p = player([a], { loading: true });
  p.element('mixPlay').onclick();
  assert.equal(p.world.mixState().current, null);
  p.world.jamSongs = [a, b];
  assert.doesNotThrow(() => p.world.showSetlist());
  p.release();
  await settle();
  assert.deepEqual(Array.from(p.world.mixDebug().plan, s => s.t.id), ['a', 'b']);
  assert.equal(p.world.mixState().next.B.t.id, 'b');
});

test('the last song finishes playback on the audio clock', async () => {
  const p = player([song('a')]);
  p.element('mixPlay').onclick();
  await settle();
  const state = p.world.mixState();
  p.ctx.currentTime = state.timeAt(state.current, state.current.s.end) + 0.01;
  p.tick(50);
  assert.equal(p.world.mixState().running, false);
  assert.equal(p.world.mixState().current, null);
  assert.equal(p.element('mixNow').textContent, 'Set finished.');
});

test('adding another song cancels completion of the former last song', async () => {
  const a = song('a'), p = player([a]);
  p.element('mixPlay').onclick();
  await settle();
  const first = p.world.mixState();
  const oldEnd = first.timeAt(first.current, first.current.s.end);
  p.world.jamSongs = [a, song('b')];
  p.world.showSetlist();
  await settle();
  p.ctx.currentTime = oldEnd + 0.01;
  p.tick(50);
  assert.equal(p.world.mixState().running, true);
  assert.equal(p.world.mixState().current.t.id, 'b');
});

for (const action of ['mixStop', 'mixSkip', 'mixPlay']) {
  test(`${action} cancels previously scheduled percussion and effects`, async () => {
    const p = player([song('a'), song('b')], { beats: true });
    p.element('mixPlay').onclick();
    await settle();
    const before = p.sources.length;
    p.tick(25);
    const effects = p.sources.slice(before);
    assert(effects.some(s => s.started[0] > p.ctx.currentTime + 1), 'a future transition effect was scheduled');
    p.element(action).onclick();
    assert(effects.every(s => s.stopped === 0), 'every scheduled effect must stop immediately');
    await settle();
  });
}

// A song added a moment ago: analysed (so it's in the set) but its parts aren't split yet.
const preparing = id => Object.assign(song(id), { status: 'planned', stems: undefined, stem_seconds: undefined, url: `/data/${id}/original.opus` });

test('a song still being prepared plays from its original, and its parts take over once ready', async () => {
  const p = player([preparing('a')]);
  p.world.plannable = t => !!t.analysis;
  p.element('mixPlay').onclick();
  await settle();
  let st = p.world.mixState();
  assert.equal(st.running && st.warming, true, 'playing, from the original');
  assert.equal(st.current.t.id, 'a');
  p.world.jamSongs = [preparing('a'), song('b')];  // another song gets ready first
  p.world.showSetlist();
  await settle();
  st = p.world.mixState();
  assert.equal(st.warming, true, 'the plan holds: nothing can mix out of a song without its parts');
  assert.deepEqual(Array.from(p.world.mixDebug().plan, s => s.t.id), ['a']);
  p.world.jamSongs = [song('a'), song('b')];  // now it's ready too
  p.world.showSetlist();
  await settle();
  st = p.world.mixState();
  assert.equal(st.warming, false);
  assert.equal(st.current.t.status, 'ready', 'its parts swapped in, same deck');
  assert.equal(st.next?.B.t.id, 'b', 'and the next song is lined up');
});

test('a song that is never ready by its end moves the set on to what is', async () => {
  const p = player([preparing('a')]);
  p.world.plannable = t => !!t.analysis;
  p.element('mixPlay').onclick();
  await settle();
  p.world.jamSongs = [preparing('a'), song('b')];
  p.world.showSetlist();
  await settle();
  const st = p.world.mixState();
  p.ctx.currentTime = st.timeAt(st.current, st.current.s.end) + 0.01;
  p.tick(50);
  await settle();
  assert.equal(p.world.mixState().current?.t.id, 'b');
});

test('if a warm song\'s parts fail to load, it plays out and the next song starts', async () => {
  const p = player([preparing('a')]);
  p.world.plannable = t => !!t.analysis;
  p.element('mixPlay').onclick();
  await settle();
  const realFetch = p.world.fetch;
  p.world.fetch = async (url, opts) => (url.startsWith('/data/a/') ? Promise.reject(new Error('network')) : realFetch(url, opts));
  p.world.jamSongs = [song('a'), song('b')];  // a is ready now, but its parts won't download
  p.world.showSetlist();
  await settle();
  const st = p.world.mixState();
  assert.equal(st.current.t.id, 'a');
  p.ctx.currentTime = st.timeAt(st.current, st.current.s.end) + 0.01;
  p.tick(50);
  await settle();
  assert.equal(p.world.mixState().running, true, 'not stuck in silence');
  assert.equal(p.world.mixState().current?.t.id, 'b');
});

test('Play starts a ready song from its original file, then its parts take over', async () => {
  const p = player([song('a'), song('b')]), asked = [];
  const realFetch = p.world.fetch;
  p.world.fetch = async (url, opts) => { asked.push(url); return realFetch(url, opts); };
  p.element('mixPlay').onclick();
  await settle();
  const audio = asked.filter(u => u.startsWith('/data/a/'));
  assert.equal(audio[0], '/data/a/original.opus', 'the one small file comes first');
  assert.deepEqual(audio.slice(1).sort(), STEMS.map(st => `/data/a/${st}.flac`).sort(), 'then its four parts');
  const st = p.world.mixState();
  assert.equal(st.current.t.id, 'a');
  assert.equal(st.current.clip.bufs.bass.duration, 120, 'the parts swapped in');
  assert.equal(st.next?.B.t.id, 'b', 'and the next song is lined up');
});

test('if a song\'s parts fail to download after Play, it plays out and the next song starts', async () => {
  const p = player([song('a'), song('b')]);
  const realFetch = p.world.fetch;
  p.world.fetch = async (url, opts) => (url.startsWith('/data/a/') && url.endsWith('.flac') ? Promise.reject(new Error('network')) : realFetch(url, opts));
  p.element('mixPlay').onclick();
  await settle();
  const st = p.world.mixState();
  assert.equal(st.running, true, 'the music already playing carries on');
  assert.equal(st.current.t.id, 'a');
  p.ctx.currentTime = st.timeAt(st.current, st.current.s.end) + 0.01;
  p.tick(50);
  await settle();
  assert.equal(p.world.mixState().current?.t.id, 'b');
});

test('a stopped song failing to load its parts cannot cancel the restarted set completion', async () => {
  const p = player([song('a')]);
  const fetch = p.world.fetch;
  let reject;
  p.world.fetch = url => url === '/data/a/drums.flac' ? new Promise((_, fail) => { reject = fail; }) : fetch(url);
  p.element('mixPlay').onclick();
  await settle();
  p.element('mixStop').onclick();
  p.world.tracks = [song('b')];
  p.world.seen.add('b');
  p.element('mixPlay').onclick();
  await settle();
  reject(new Error('old download failed'));
  await settle();
  const st = p.world.mixState();
  assert.equal(st.current.t.id, 'b');
  p.ctx.currentTime = st.timeAt(st.current, st.current.s.end) + .01;
  p.tick(50);
  assert.equal(p.world.mixState().running, false);
});

test('after a reload the set carries on from the saved song and spot, without replaying earlier songs', async () => {
  const p = player([song('a'), song('b'), song('c')]);
  p.world.showSetlist();
  assert.equal(p.world.mixResume(['a', 'b', 'c'], 'b', 30), true);
  for (let k = 0; k < 3; k++) await settle();
  const st = p.world.mixState();
  assert.equal(st.current.t.id, 'b');
  assert(Math.abs(st.posAt(st.current, p.ctx.currentTime) - 30) < 1, 'at the saved spot');
  assert.equal(st.next?.B.t.id, 'c', 'the next mix is lined up');
  p.world.showSetlist();
  await settle();
  assert.deepEqual(Array.from(p.world.mixDebug().plan, s => s.t.id), ['a', 'b', 'c'], 'a, already played, does not come round again');
});

test('a resumed song that is gone carries on from the next one', async () => {
  const p = player([song('a'), song('c')]);
  assert.equal(p.world.mixResume(['a', 'b', 'c'], 'b', 30), true);
  for (let k = 0; k < 3; k++) await settle();
  assert.equal(p.world.mixState().current.t.id, 'c');
});

test('a spot saved inside a mix picks up at the start of the next song', async () => {
  const p = player([song('a'), song('b')]);
  p.world.mixResume(['a', 'b'], 'a', 115);  // a's 120 s are nearly over: its mix into b had begun
  for (let k = 0; k < 3; k++) await settle();
  assert.equal(p.world.mixState().current.t.id, 'b');
});

test('Stop and final completion clear saved playback immediately', async () => {
  const p = player([song('a')]);
  let cleared = 0;
  p.world.clearMixResume = () => cleared++;
  p.world.mixResume(['a'], 'a', 30);
  await settle();
  assert.equal(cleared, 0, 'starting playback keeps its save');
  p.element('mixStop').onclick();
  assert.equal(cleared, 1, 'Stop clears without waiting for a timer');
  p.world.mixResume(['a'], 'a', 30);
  await settle();
  const st = p.world.mixState();
  p.ctx.currentTime = st.timeAt(st.current, st.current.s.end) + .01;
  p.tick(50);
  assert.equal(cleared, 2, 'completion clears without waiting for a save timer');
});

test('a still-preparing saved song resumes from its original and swaps in its stems', async () => {
  const pending = song('b'); pending.status = 'planned';
  const p = player([song('a'), pending, song('c')]);
  p.world.plannable = t => !!t.analysis;
  assert.equal(p.world.mixResume(['a', 'b', 'c'], 'b', 30), true);
  await settle();
  let st = p.world.mixState();
  assert.equal(st.current.t.id, 'b');
  assert.equal(st.warming, true);
  assert(Math.abs(st.posAt(st.current, p.ctx.currentTime) - 30) < 1);
  assert.deepEqual(Array.from(p.world.mixDebug().plan, s => s.t.id), ['a', 'b']);
  p.world.tracks = [song('a'), song('b'), song('c')];
  p.world.showSetlist();
  for (let k = 0; k < 3; k++) await settle();
  st = p.world.mixState();
  assert.equal(st.current.t.id, 'b');
  assert.equal(st.warming, false);
  assert.equal(st.next?.B.t.id, 'c');
});

test('a resumed song that never gets ready moves forward without replaying earlier songs', async () => {
  const pending = song('b'); pending.status = 'planned';
  const p = player([song('a'), pending, song('c')]);
  p.world.plannable = t => !!t.analysis;
  p.world.mixResume(['a', 'b', 'c'], 'b', 30);
  await settle();
  const st = p.world.mixState();
  p.ctx.currentTime = st.timeAt(st.current, st.current.s.end) + .01;
  p.tick(50);
  await settle();
  assert.equal(p.world.mixState().current.t.id, 'c');
});

for (const afterEnd of [false, true]) {
  test(`a next song loaded ${afterEnd ? 'after the song ends' : 'after the transition deadline'} starts on a fresh clock`, async () => {
    const p = player([song('a'), song('b')]), fetch = p.world.fetch;
    let release;
    const loaded = new Promise(resolve => { release = resolve; });
    p.world.fetch = async url => { if (url.startsWith('/data/b/')) await loaded; return fetch(url); };
    p.element('mixPlay').onclick();
    await settle();
    const a = p.world.mixState(), end = a.timeAt(a.current, a.current.s.end);
    p.ctx.currentTime = afterEnd ? end + 1 : a.timeAt(a.current, a.current.s.exit) + 1;
    release();
    await settle();
    assert.equal(p.world.mixState().next, null, 'a missed transition is not scheduled in the past');
    assert.equal(p.world.mixState().current.t.id, 'a', 'the current song can finish');
    p.ctx.currentTime = Math.max(p.ctx.currentTime, end + .01);
    p.tick(50);
    await settle();
    const b = p.world.mixState();
    assert.equal(b.current.t.id, 'b');
    assert(b.current.when >= p.ctx.currentTime, 'the next song starts on the current audio clock');
    assert.equal(b.current.srcs[0].started[1], b.current.bufOffset);
    assert.equal(b.posAt(b.current, b.current.when), b.current.s.entry);
    p.tick(50);
    assert.equal(p.world.mixState().current, b.current, 'the song starts only once');
  });
}

test('Play with nothing analysed plays the newest downloaded song, then its analysis and parts take over', async () => {
  const downloaded = id => ({ id, title: `${id}.opus`, status: 'analysing', url: `/data/${id}/original.opus` });
  const p = player([downloaded('older'), downloaded('newest')]);
  p.world.plannable = t => !!t.analysis?.camelot && t.status !== 'error';
  p.world.excluded.add('newest');  // never ticked: Play ticks the song it starts
  p.element('mixPlay').onclick();
  await settle();
  let st = p.world.mixState();
  assert.equal(st.running && st.warming, true, 'playing straight from the download');
  assert.equal(st.current.t.id, 'newest', 'the newest song you added');
  assert.equal(p.world.excluded.has('newest'), false, 'and it joins tonight\'s set');
  p.tick(100);
  assert.doesNotMatch(p.element('mixNow').textContent, /NaN|undefined/, 'the status line copes with no tempo yet');

  p.world.tracks = [downloaded('older'), Object.assign(song('newest'), { status: 'planned', stems: undefined, stem_seconds: undefined })];
  p.world.showSetlist();  // its analysis lands
  await settle();
  st = p.world.mixState();
  assert.equal(st.warming && st.current.t.id === 'newest', true, 'it keeps playing, unbroken');
  assert.deepEqual(Array.from(p.world.mixSetlist().order, t => t.id), ['newest'], 'and the set is planned around it');

  p.world.tracks = [downloaded('older'), song('newest')];
  p.world.showSetlist();  // its parts are ready
  await settle();
  st = p.world.mixState();
  assert.equal(st.warming, false);
  assert.equal(st.current.t.status, 'ready', 'its parts swapped in, same deck');
  assert.equal(st.current.t.analysis.bpm, 120, 'with its real analysis');
});

test('with nothing at all to play, Play still says to tick a song', async () => {
  const p = player([]);
  p.world.plannable = t => !!t.analysis?.camelot;
  p.element('mixPlay').onclick();
  await settle();
  assert.equal(p.world.mixState().running, false);
  assert.match(p.element('mixNow').textContent, /Tick at least one song/);
});


test('a saved unanalysed download resumes at its saved position', async () => {
  const t = { id: 'pending', title: 'Pending.opus', status: 'analysing', url: '/data/pending/original.opus' };
  const p = player([t]);
  p.world.plannable = t => !!t.analysis?.camelot && t.status !== 'error';
  assert.equal(p.world.mixResume(['pending'], 'pending', 30), true);
  await settle();
  const st = p.world.mixState();
  assert.equal(st.current.t.id, 'pending');
  assert.equal(st.warming, true);
  assert(Math.abs(st.posAt(st.current, p.ctx.currentTime) - 30) < 1);
});

for (const status of ['missing', 'error']) {
  test(`resume does not start an unavailable unanalysed download (${status})`, async () => {
    const p = player(status === 'missing' ? [] : [{ id: 'pending', title: 'Pending.opus', status, url: '/data/pending/original.opus' }]);
    p.world.plannable = t => !!t.analysis?.camelot && t.status !== 'error';
    assert.equal(p.world.mixResume(['pending'], 'pending', 30), false);
    assert.equal(p.world.mixState().running, false);
  });
}

test('an unanalysed original finishing moves to a song that became ready', async () => {
  const pending = { id: 'pending', title: 'Pending.opus', status: 'analysing', url: '/data/pending/original.opus' };
  const p = player([pending]);
  p.world.plannable = t => !!t.analysis?.camelot && t.status !== 'error';
  p.element('mixPlay').onclick();
  await settle();
  p.world.tracks = [pending, song('next')];
  p.world.seen.add('next');
  p.world.showSetlist();
  const st = p.world.mixState();
  p.ctx.currentTime = st.timeAt(st.current, st.current.s.end) + .01;
  p.tick(50);
  await settle();
  assert.equal(p.world.mixState().current?.t.id, 'next');
  assert.equal(p.world.mixState().running, true);
});

for (const lufs of [-15, -3]) {
  test(`an unanalysed original adopts its analysed loudness smoothly (${lufs} LUFS)`, async () => {
    const t = { id: 'pending', title: 'Pending.opus', status: 'analysing', url: '/data/pending/original.opus' };
    const p = player([t]);
    p.world.plannable = t => !!t.analysis?.camelot && t.status !== 'error';
    p.element('mixPlay').onclick();
    await settle();
    const deck = p.world.mixState().current;
    assert.equal(deck.trim.gain.value, 1);
    const analysed = song('pending');
    analysed.analysis.lufs = lufs;
    p.world.tracks = [analysed];
    p.world.showSetlist();
    await settle();
    assert.equal(p.world.mixState().current, deck);
    assert(deck.trim.gain.ramps.some(r => Math.abs(r.value - 10 ** (Math.min(6, -9 - lufs) / 20)) < 1e-9 && r.time > p.ctx.currentTime),
      'the existing deck ramps to its analysed loudness');
  });
}

test('a resumed unanalysed song ends forward without replaying earlier songs', async () => {
  const pending = { id: 'pending', title: 'Pending.opus', status: 'analysing', url: '/data/pending/original.opus' };
  const p = player([song('played'), pending, song('next')]);
  p.world.plannable = t => !!t.analysis?.camelot && t.status !== 'error';
  assert.equal(p.world.mixResume(['played', 'pending', 'next'], 'pending', 30), true);
  await settle();
  const st = p.world.mixState();
  assert.equal(st.current.t.id, 'pending');
  p.ctx.currentTime = st.timeAt(st.current, st.current.s.end) + .01;
  p.tick(50);
  await settle();
  assert.equal(p.world.mixState().current?.t.id, 'next');
});

test('a completed original stays played when its analysis arrives, including after reload', async () => {
  const pending = { id: 'pending', title: 'Pending.opus', status: 'analysing', url: '/data/pending/original.opus' };
  const p = player([pending]);
  p.world.plannable = t => !!t.analysis?.camelot && t.status !== 'error';
  p.element('mixPlay').onclick();
  await settle();
  p.world.tracks = [pending, song('next')];
  p.world.seen.add('next');
  const st = p.world.mixState();
  p.ctx.currentTime = st.timeAt(st.current, st.current.s.end) + .01;
  p.tick(50);
  await settle();
  assert.equal(p.world.mixState().current?.t.id, 'next');
  const saved = Array.from(p.world.mixDebug().ids ?? p.world.mixDebug().plan.map(s => s.t.id));
  assert.deepEqual(saved, ['pending', 'next'], 'resume retains completed originals without analysis');
  p.world.tracks = [song('pending'), song('next')];
  p.world.showSetlist();
  await settle();
  assert.equal(p.world.mixState().next, null);
  assert.deepEqual(Array.from(p.world.mixDebug().plan, s => s.t.id), ['next']);

  const reloaded = player([pending, song('next')]);
  reloaded.world.plannable = p.world.plannable;
  assert.equal(reloaded.world.mixResume(saved, 'next', 10), true);
  await settle();
  reloaded.world.tracks = [song('pending'), song('next')];
  reloaded.world.showSetlist();
  await settle();
  assert.equal(reloaded.world.mixState().next, null, 'late analysis after reload also stays played');
  reloaded.element('mixStop').onclick();
  reloaded.element('mixPlay').onclick();
  await settle();
  assert.equal(reloaded.world.mixDebug().plan.length, 2, 'a new set can play both songs again');
});

test('Stop cancels original sources still waiting for a scheduled stem replacement', async () => {
  const pending = { id: 'pending', title: 'Pending.opus', status: 'analysing', url: '/data/pending/original.opus' };
  const p = player([pending]);
  p.world.plannable = t => !!t.analysis?.camelot && t.status !== 'error';
  p.element('mixPlay').onclick();
  await settle();
  const originals = [...p.world.mixState().current.srcs];
  p.world.tracks = [song('pending')];
  p.world.showSetlist();
  await settle();
  assert(originals.every(s => s.stopped > p.ctx.currentTime), 'replacement has a future stop');
  const replacements = [...p.world.mixState().current.srcs];
  p.element('mixStop').onclick();
  assert(originals.every(s => s.stopped <= p.ctx.currentTime), 'Stop cancels originals immediately');
  assert(replacements.every(s => s.stopped <= p.ctx.currentTime), 'Stop also cancels replacement sources');
});

for (const action of ['mixStop', 'mixSkip', 'mixPlay', 'completion']) {
  test(`${action} disconnects an echo even after its transition has handed over`, async () => {
    const b = song('b'); b.analysis.bpm = 170;
    const c = song('c'); c.analysis.bpm = 170;
    const p = player(action === 'mixSkip' ? [song('a'), b, c] : [song('a'), b]);
    p.element('bigJump').value = 'echo';
    p.element('mixPlay').onclick();
    await settle();
    const transition = p.world.mixState().next;
    assert.equal(transition.style, 'reset');
    const echo = p.nodes.find(n => n.delayTime);
    const feedback = p.nodes.find(n => n.connections.includes(echo) && n.gain.value === .6);
    const output = p.nodes.find(n => n.gain.value === .7);
    assert(output.connections.length > 0);
    p.ctx.currentTime = transition.end + .2;
    p.tick(50);
    await settle();
    assert.equal(p.world.mixState().current.t.id, 'b');
    if (action === 'completion') {
      p.ctx.currentTime = transition.tExit + 16.1;
      p.tick(50);
    } else p.element(action).onclick();
    assert.equal(output.connections.length, 0, 'echo output disconnected');
    assert.equal(feedback.connections.length, 0, 'feedback loop disconnected');
    assert.equal(echo.connections.length, 0, 'delay disconnected');
    await settle();
  });
}

test('a transition sweep keeps playing through its full noise envelope', async () => {
  const p = player([song('a'), song('b')], { beats: true });
  p.element('mixPlay').onclick();
  await settle();
  const before = p.sources.length;
  p.tick(25);
  const sweep = p.sources.slice(before).find(s => s.buffer && s.started[0] > p.ctx.currentTime + 1);
  assert(sweep, 'a future noise sweep exists');
  assert.equal(sweep.buffer.duration, 1);
  assert.equal(sweep.loop, true, 'short noise buffer loops for the full sweep');
  const hit = p.world.mixState().next.tSwap;
  assert.equal(sweep.stopped, hit, 'noise stops exactly when the envelope ends');
  assert(sweep.stopped - sweep.started[0] > sweep.buffer.duration);
});

test('mixPlaySong plays the song asked for: from its download before analysis, or the set starting from it', async () => {
  const fresh = { id: 'asked', title: 'asked.opus', status: 'analysing', url: '/data/asked/original.opus' };
  const newer = { id: 'newer', title: 'newer.opus', status: 'analysing', url: '/data/newer/original.opus' };
  let p = player([fresh, newer]);
  p.world.plannable = t => !!t.analysis?.camelot && t.status !== 'error';
  assert.equal(p.world.mixPlaySong('asked'), true);
  await settle();
  assert.equal(p.world.mixState().current.t.id, 'asked', 'the one asked for, not the newest');
  assert.equal(p.world.mixState().warming, true, 'straight from its download');

  p = player([song('a'), song('b'), song('c')]);
  p.world.plannable = t => !!t.analysis?.camelot;
  assert.equal(p.world.mixPlaySong('c'), true);
  await settle();
  assert.equal(p.world.mixState().current.t.id, 'c', 'a ready song starts the set from itself');
  assert.equal(p.world.mixPlaySong('missing'), false);
});
