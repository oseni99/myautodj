const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');
const source = fs.readFileSync(path.join(__dirname, '..', 'library.js'), 'utf8');
const settle = () => new Promise(setImmediate);
const response = (body, owner = 'ann', status = 200) => ({ ok: status === 200, status, headers: { get: () => owner }, json: async () => body });
function page(fetch, { timers = false, storage = new Map([['edge1:ann:incoming', '[{"id":"queued"}]']]) } = {}) {
  const reads = [], writes = [], urls = [], navigation = [], states = [], deadlines = [];
  const world = {
    AudioContext: function () {}, navigator: {}, window: { drawLibraryStatus: state => states.push(state) },
    document: { cookie: 'mydj_name=bob', addEventListener() {} },
    localStorage: { getItem: key => { reads.push(key); return storage.get(key) ?? null; }, setItem: key => writes.push(key) },
    location: { reload: () => navigation.push('reload'), replace: url => navigation.push(url) },
    setInterval() {}, AbortController,
    setTimeout: timers ? fn => { deadlines.push(fn); return fn; } : setTimeout,
    clearTimeout: timers ? () => {} : clearTimeout,
    fetch: (url, options) => { urls.push(url); return fetch(url, options); },
  };
  vm.createContext(world);
  vm.runInContext(source, world);
  world.refresh = world.loadTracks;
  return { world, reads, writes, urls, navigation, states, deadlines, run: code => vm.runInContext(code, world) };
}
const normal = url => response(url === '/api/me' ? { name: 'ann' } : url === '/api/tracks' ? [{ id: 'song', youtube_id: 'queued', analysis: { camelot: '8A' } }] : null);

test('session verification precedes all account storage and backend requests despite a different readable cookie', async () => {
  let verify;
  const p = page(url => url === '/api/me' ? new Promise(resolve => { verify = resolve; }) : normal(url));
  const loading = p.world.loadTracks();
  assert.deepEqual(p.reads, []);
  assert.deepEqual(p.urls, ['/api/me']);
  assert.throws(() => p.run('storeKey("resume")'), /not verified/);
  p.world.window.addIncoming([{ id: 'too-early' }]);
  assert.equal(p.run('incoming.length'), 0);
  verify(response({ name: 'ann' }));
  assert.equal(await loading, true);
  assert.deepEqual(p.reads, ['edge1:ann:incoming', 'edge1:ann:picked', 'edge1:ann:library'], 'the remembered library is read only after verification, in the account namespace');
  assert.equal(p.run('storeKey("resume")'), 'edge1:ann:resume');
  assert.equal(p.run('tracks[0].id'), 'song');
  assert.equal(p.run('incoming.length'), 0);
});

test('a fresh edge account ignores discarded account state and another account namespace', async () => {
  const storage = new Map([
    ['incoming:ann', '[{"id":"queued"}]'], ['picked:ann', '["song"]'],
    ['edge1:bob:incoming', '[{"id":"queued"}]'], ['edge1:bob:picked', '["song"]'],
  ]);
  const p = page(normal, { storage });
  assert.equal(await p.world.loadTracks(), true);
  assert.equal(p.run('incoming.length'), 0);
  assert.equal(p.run('inMix(tracks[0])'), false);
  assert.deepEqual(p.reads, ['edge1:ann:incoming', 'edge1:ann:picked', 'edge1:ann:library']);
  assert.deepEqual(p.writes, ['edge1:ann:library'], 'only the loaded library is remembered, under this account');
  p.world.window.addIncoming([{ id: 'new' }]);
  p.run('savePicks()');
  assert.deepEqual(p.writes, ['edge1:ann:library', 'edge1:ann:incoming', 'edge1:ann:picked']);
});

test('failed hosted jam lookup keeps saved queue untouched, stops polling and recovers only on Retry', async () => {
  let fail = true;
  const p = page(url => url === '/api/jams/mine' && fail ? response(null, 'ann', 503) : normal(url));
  assert.equal(await p.world.loadTracks(), false);
  assert.equal(p.run('libraryState'), 'failed');
  assert.equal(p.run('tracks.length'), 0);
  assert.equal(p.run('incoming.length'), 1);
  assert.deepEqual(p.writes, []);
  const before = p.urls.length;
  await p.world.poll(); await p.world.loadTracks();
  assert.equal(p.urls.length, before);
  fail = false;
  assert.equal(await p.world.retryLibrary(), true);
  assert.equal(p.run('libraryState'), 'ready');
  assert.equal(p.urls.filter(url => url === '/api/library/start').length, 1);
});

test('hosted jam account mismatch reloads before parsing or adopting tracks or selections', async () => {
  let parsed = false;
  const p = page(url => url === '/api/jams/mine' ? response(null, 'bob') : url === '/api/tracks'
    ? { ...response([]), json: async () => { parsed = true; return []; } } : normal(url));
  assert.equal(await p.world.loadTracks(), false);
  assert.deepEqual(p.navigation, ['reload']);
  assert.equal(parsed, false);
  assert.deepEqual(p.writes, []);
});

test('initial backend timeout aborts the only in-flight request and Retry starts a fresh load', async () => {
  let stalled = true, aborted = false;
  const p = page((url, options) => url === '/api/tracks' && stalled ? new Promise((resolve, reject) => {
    options.signal.addEventListener('abort', () => { aborted = true; reject(new Error('aborted')); });
  }) : normal(url), { timers: true });
  const first = p.world.loadTracks(), second = p.world.loadTracks();
  assert.equal(first, second);
  await settle();
  p.deadlines.at(-1)();
  assert.equal(await first, false);
  assert.equal(aborted, true);
  assert.equal(p.run('libraryState'), 'failed');
  stalled = false;
  assert.equal(await p.world.retryLibrary(), true);
});

test('a transient later polling error retains a ready library', async () => {
  let fail = false;
  const p = page(url => url === '/api/tracks' && fail ? response(null, 'ann', 503) : normal(url));
  await p.world.loadTracks(); fail = true;
  assert.equal(await p.world.loadTracks(), false);
  assert.equal(p.run('libraryState'), 'ready');
  assert.equal(p.run('tracks[0].id'), 'song');
});

function guest(fetch) {
  const elements = new Map(), urls = [], navigation = [];
  const element = id => {
    if (!elements.has(id)) elements.set(id, { value: '', hidden: true, dataset: {}, classList: { add() {}, remove() {} } });
    return elements.get(id);
  };
  const world = {
    document: { getElementById: element, addEventListener() {} },
    location: { pathname: '/jam/abcdef', replace: url => navigation.push(url), reload: () => navigation.push('reload') },
    hostName: String, jamName: String, songName: t => ({ title: t.title }),
    setInterval() {}, clearInterval() {}, setTimeout, clearTimeout, AbortController,
    fetch: (url, options) => { urls.push([url, options?.method]); return fetch(url, options); },
  };
  vm.createContext(world);
  const html = fs.readFileSync(path.join(__dirname, '..', 'jam.html'), 'utf8');
  vm.runInContext(html.slice(html.indexOf('const $ ='), html.lastIndexOf('</script>')), world);
  return { world, element, urls, navigation, run: code => vm.runInContext(code, world) };
}
const jam = { host: 'ann', songs: [], tracks: [], downloading: [], in_jam: [], now: null };

test('static guest verifies identity then joins before loading private jam and library data', async () => {
  let verify;
  const p = guest(url => url === '/api/me' ? new Promise(resolve => { verify = resolve; }) : response(url === '/api/tracks' ? [] : jam));
  assert.deepEqual(p.urls, [['/api/me', undefined]]);
  await p.world.addFromYouTube([{ id: 'early' }]);
  assert.equal(p.urls.length, 1);
  verify(response({ name: 'ann' }));
  await p.world.refresh();
  assert.deepEqual(p.urls.map(([url]) => url), ['/api/me', '/api/jams/abcdef/join', '/api/jams/abcdef', '/api/tracks']);
  assert.equal(p.urls[1][1], 'POST');
  assert.equal(p.run('jamState'), 'ready');
  assert.equal(p.element('jam').inert, false);
});

test('failed guest join shows Retry and never loads or mutates the jam until it succeeds', async () => {
  let fail = true;
  const p = guest(url => url === '/api/me' ? response({ name: 'ann' }) : url.endsWith('/join') && fail
    ? response({}, 'ann', 503) : response(url === '/api/tracks' ? [] : jam));
  await p.world.refresh();
  assert.equal(p.run('jamState'), 'failed');
  assert.equal(p.element('retry').hidden, false);
  assert.deepEqual(p.urls.map(([url]) => url), ['/api/me', '/api/jams/abcdef/join']);
  await p.world.poll();
  assert.equal(p.urls.length, 2);
  fail = false;
  p.element('retry').onclick();
  await p.world.refresh();
  assert.equal(p.run('jamState'), 'ready');
});

test('guest account switch discards responses before rendering private membership', async () => {
  const p = guest(url => url === '/api/me' ? response({ name: 'ann' }) : response(url === '/api/tracks' ? [] : jam, 'bob'));
  await p.world.refresh();
  assert.deepEqual(p.navigation, ['reload']);
  assert.equal(p.run('state'), null);
  assert.equal(p.run('jamState'), 'failed');
});

test('a failed guest download stays retryable after its progress record expires', async () => {
  let downloading = [];
  const p = guest(url => response(url === '/api/me' ? { name: 'ann' } : url === '/api/tracks' ? [] : { ...jam, downloading }));
  await p.world.refresh();
  p.run('asked.add("video")');
  downloading = [{ id: 'video', status: 'error', error: 'Download failed' }];
  await p.world.refresh();
  assert.equal(p.run('added("video")'), false);
  downloading = [];
  await p.world.refresh();
  assert.equal(p.run('added("video")'), false, 'expired failure cannot turn the result back into Added');
});

test('a guest can retry when failed progress expired while the tab was hidden', async () => {
  const p = guest(url => response(url === '/api/me' ? { name: 'ann' } : url === '/api/tracks' ? [] : jam));
  await p.world.refresh();
  p.run('asked.add("video")');
  await p.world.refresh();
  assert.equal(p.run('added("video")'), false, 'missing progress is not proof that the song was added');
});

test('active guest progress stays Added even when the local request marker was cleared', async () => {
  const p = guest(url => response(url === '/api/me' ? { name: 'ann' } : url === '/api/tracks' ? [] : {
    ...jam, downloading: [{ id: 'video', status: 'queued' }],
  }));
  await p.world.refresh();
  assert.equal(p.run('asked.has("video")'), false);
  assert.equal(p.run('added("video")'), true);
});

test('a completed guest song stays Added after progress expires, until the host removes it', async () => {
  let videos = ['video'];
  const p = guest(url => response(url === '/api/me' ? { name: 'ann' } : url === '/api/tracks' ? [] : { ...jam, youtube_ids: videos }));
  await p.world.refresh();
  p.run('asked.add("video")');
  await p.world.refresh();
  assert.equal(p.run('added("video")'), true, 'current jam membership keeps the completed song Added');
  videos = [];
  await p.world.refresh();
  assert.equal(p.run('added("video")'), false);
});

test('an older guest download failure cannot clear a retry still being submitted', async () => {
  let downloading = [];
  const p = guest(url => response(url === '/api/me' ? { name: 'ann' } : url === '/api/tracks' ? [] : { ...jam, downloading }));
  await p.world.refresh();
  p.run('asked.add("video"); submitting.add("video")');
  downloading = [{ id: 'video', status: 'error', error: 'Earlier attempt failed' }];
  await p.world.refresh();
  assert.equal(p.run('added("video")'), true);
  downloading = [{ id: 'video', status: 'queued' }];
  p.run('submitting.delete("video")');
  await p.world.refresh();
  assert.equal(p.run('added("video")'), true, 'accepted retry remains marked Added while its own progress is present');
});

function login(fetch) {
  const elements = new Map(), events = new Map(), urls = [], navigation = [], timers = new Map();
  const element = id => {
    if (!elements.has(id)) {
      const classes = new Set();
      elements.set(id, { value: id === 'name' ? 'ann' : id === 'password' ? 'secret' : '', classes,
        classList: { remove: name => classes.delete(name), toggle: (name, on) => on ? classes.add(name) : classes.delete(name), add: name => classes.add(name) },
        addEventListener: (type, fn) => events.set(type, fn) });
    }
    return elements.get(id);
  };
  const world = {
    document: { getElementById: element, querySelectorAll: () => [] },
    location: { search: '', replace: url => navigation.push(url) }, URLSearchParams, AbortController,
    setTimeout(fn, ms) { timers.set(fn, ms); return fn; }, clearTimeout(fn) { timers.delete(fn); },
    fetch: (url, options) => { urls.push(url); return fetch(url, options); },
  };
  vm.createContext(world);
  const html = fs.readFileSync(path.join(__dirname, '..', 'login.html'), 'utf8');
  vm.runInContext(html.slice(html.indexOf('const $ ='), html.lastIndexOf('</script>')), world);
  return { element, events, urls, navigation, timers, submit: () => element('form').onsubmit({ preventDefault() {} }),
    fire(ms) { const timer = [...timers].find(([, delay]) => delay === ms)?.[0]; assert(timer, `missing ${ms}ms timer`); timer(); } };
}

test('login wakes the backend once without making credential submission wait', async () => {
  const p = login(url => url === '/api/wake' ? new Promise(() => {}) : Promise.resolve(response({ next: '/' })));
  p.events.get('focusin')(); p.events.get('input')(); p.events.get('pointerdown')();
  await p.submit();
  assert.deepEqual(p.urls, ['/api/wake', '/api/login']);
  assert.deepEqual(p.navigation, ['/']);
  assert.deepEqual([...p.timers.values()], [45000], 'only the independent wake deadline remains');
});

test('a pending sign-in shows auth feedback then times out and permits a successful retry while wake is still pending', async () => {
  let retry = false, signal;
  const p = login((url, options) => {
    if (url === '/api/wake') return new Promise(() => {});
    if (retry) return Promise.resolve(response({ next: '/jam/abcdef' }));
    signal = options.signal;
    return new Promise((resolve, reject) => signal.addEventListener('abort', () => reject(new Error('aborted'))));
  });
  const first = p.submit();
  assert.equal(p.element('go').disabled, true);
  p.fire(3000);
  assert.equal(p.element('msg').textContent, 'Still signing in…');
  p.fire(15000);
  await first;
  assert.equal(signal.aborted, true);
  assert.equal(p.element('go').disabled, false);
  assert.equal(p.element('switch').hidden, false);
  assert.equal(p.element('go').textContent, 'Sign in');
  assert.match(p.element('msg').textContent, /try again/i);
  assert.equal(p.element('password').classes.has('missing'), false);
  assert.deepEqual([...p.timers.values()], [45000]);
  retry = true;
  await p.submit();
  assert.deepEqual(p.urls, ['/api/wake', '/api/login', '/api/login']);
  assert.deepEqual(p.navigation, ['/jam/abcdef']);
});

for (const status of [429, 500, 503]) {
  test(`sign-in service error ${status} restores the form without blaming credentials`, async () => {
    const p = login(url => url === '/api/wake' ? Promise.reject(new Error('wake unavailable')) : Promise.resolve(response({ detail: 'Invalid password' }, 'ann', status)));
    await p.submit();
    assert.equal(p.element('go').disabled, false);
    assert.equal(p.element('switch').hidden, false);
    assert.equal(p.element('msg').textContent, "Couldn't sign in right now. Please try again.");
    for (const id of ['name', 'password', 'invite']) assert.equal(p.element(id).classes.has('missing'), false, id);
    assert.deepEqual(p.navigation, []);
    assert.equal(p.timers.size, 0);
  });
}

test('a rejected password still marks its field and shows the server message', async () => {
  const p = login(url => Promise.resolve(response(url === '/api/wake' ? {} : { detail: 'Incorrect password.' }, 'ann', url === '/api/wake' ? 200 : 401)));
  await p.submit();
  assert.equal(p.element('password').classes.has('missing'), true);
  assert.equal(p.element('msg').textContent, 'Incorrect password.');
});

test('account requests keep the verified username after the readable cookie changes', async () => {
  const requests = [];
  const p = page((url, options) => { requests.push([url, options]); return normal(url); });
  await p.world.loadTracks();
  p.world.document.cookie = 'mydj_name=bob';
  await p.world.accountFetch('/api/youtube/download', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
  assert.equal(requests[0][0], '/api/me');
  assert.equal(requests[0][1].headers, undefined);
  for (const [url, options] of requests.slice(1)) {
    assert.equal(options.headers['X-Mydj-Account'], 'ann', url);
  }
  assert.equal(requests.at(-1)[1].headers['Content-Type'], 'application/json');
});

test('an account mismatch response reloads before its body can be adopted', async () => {
  let switched = false, parsed = false;
  const p = page(url => switched ? { ...response({}, 'bob', 409), json: async () => { parsed = true; return {}; } } : normal(url));
  await p.world.loadTracks();
  switched = true;
  await assert.rejects(p.world.accountFetch('/api/youtube/download', { method: 'POST', body: '{}' }), /Account changed/);
  assert.deepEqual(p.navigation, ['reload']);
  assert.equal(parsed, false);
  assert.equal(p.run('libraryState'), 'failed');
});

test('a guest mutation uses its verified account and rejects a changed session', async () => {
  let switched = false, mutation;
  const p = guest((url, options) => {
    if (url === '/api/me') {
      assert.equal(options.headers, undefined);
      return response({ name: 'ann' });
    }
    assert.equal(options.headers['X-Mydj-Account'], 'ann');
    if (switched) { mutation = options; return response({}, 'bob', 409); }
    return response(url === '/api/tracks' ? [] : jam);
  });
  await p.world.refresh();
  switched = true;
  await p.world.addFromYouTube([{ id: 'video' }]);
  assert.equal(mutation.headers['X-Mydj-Account'], 'ann');
  assert.deepEqual(p.navigation, ['reload']);
  assert.equal(p.run('jamState'), 'failed');
  assert.equal(p.element('jam').inert, true);
});

test('successful polling keeps an already enabled jam join button enabled', () => {
  const controls = [{ disabled: true }], views = [{ inert: true }], elements = new Map();
  const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
  const world = { libraryState: 'loading', document: { body: { classList: { toggle() {} } }, querySelectorAll: selector => selector === '.view' ? views : controls },
    $: id => { if (!elements.has(id)) elements.set(id, {}); return elements.get(id); },
  };
  world.window = world;
  vm.createContext(world);
  vm.runInContext(source.slice(source.indexOf('function libraryStatus('), source.indexOf('async function verifyIdentity(')), world);
  vm.runInContext(html.slice(html.indexOf('const gatedControls ='), html.indexOf('$("libraryRetry").onclick')), world);
  world.libraryStatus('ready');
  controls[0].disabled = false;
  world.libraryStatus('ready');
  assert.equal(controls[0].disabled, false, 'a completed jam code remains submittable after polling');
  world.libraryStatus('failed');
  assert.equal(controls[0].disabled, true);
  assert.equal(views[0].inert, true);
});

test('all queued video aliases join the same track and leave the saved incoming list', async () => {
  const storage = new Map([['edge1:ann:incoming', '[{"id":"original"},{"id":"canonical"},{"id":"other"}]']]);
  const track = { id: 'song', youtube_id: 'canonical', youtube_ids: ['original', 'canonical'], status: 'ready', analysis: { camelot: '8A' } };
  const p = page(url => url === '/api/tracks' ? response([track]) : normal(url), { storage });
  assert.equal(await p.world.loadTracks(), true);
  assert.deepEqual(JSON.parse(p.run('JSON.stringify(incoming)')), [{ id: 'other' }]);
  assert.equal(p.run('inMix(tracks[0])'), true);
});

// Row 10: while the app wakes, this phone's last copy of your library shows, read-only, until the live one arrives.
test('a returning visit shows the remembered library at once, then the live one replaces it', async () => {
  let release;
  const remembered = [{ id: 'old', title: 'Remembered song', analysis: { camelot: '8A' } }];
  const storage = new Map([['edge1:ann:library', JSON.stringify(remembered)], ['edge1:bob:library', '[{"id":"bobs"}]']]);
  const p = page(url => url === '/api/tracks' ? new Promise(r => { release = r; }) : normal(url), { storage });
  let shown = 0;
  p.world.window.showRemembered = () => { shown++; };
  const loading = p.world.loadTracks();
  for (let i = 0; i < 5 && !release; i++) await settle();
  assert.equal(shown, 1, 'shown while Modal is still starting');
  assert.equal(p.run('tracks[0].id'), 'old', "this account's songs, never bob's");
  assert.equal(p.run('libraryState'), 'loading', 'and still read-only');
  release(response([{ id: 'song', youtube_id: 'queued', analysis: { camelot: '8A', beats: [1, 2, 3] } }]));
  assert.equal(await loading, true);
  assert.equal(p.run('tracks[0].id'), 'song', 'the live library replaces it');
  assert.equal(p.run('JSON.parse(rememberedSaved)[0].analysis.beats'), undefined, 'the copy kept is slim');
});

test('with nothing remembered, nothing is shown early', async () => {
  const p = page(normal, { storage: new Map() });
  let shown = 0;
  p.world.window.showRemembered = () => { shown++; };
  assert.equal(await p.world.loadTracks(), true);
  assert.equal(shown, 0, 'the placeholders stay until the real library');
});

test('the status line and page state follow what is on screen while loading', () => {
  const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8'), elements = new Map(), classes = {};
  const world = { libraryState: 'loading', document: { body: { classList: { toggle: (c, on) => { classes[c] = on; } } }, querySelectorAll: () => [] },
    $: id => { if (!elements.has(id)) elements.set(id, {}); return elements.get(id); },
    tracks: [{ id: 'a', analysis: { camelot: '8A', duration: 200 } }], excluded: new Set(), plannable: t => !!t.analysis?.camelot,
    drawLibrary() {}, plural: (n, w) => `${n} ${w}${n === 1 ? '' : 's'}`, minutes: () => 3 };
  world.window = world;
  vm.createContext(world);
  vm.runInContext(html.slice(html.indexOf('const gatedControls ='), html.indexOf('$("libraryRetry").onclick')), world);
  world.drawLibraryStatus('loading');
  assert.equal(world.$('libraryStatusText').textContent, 'Getting your library ready.');
  assert.deepEqual(classes, { waking: true, remembered: false });
  world.showRemembered();
  assert.equal(world.$('libraryStatusText').textContent, 'Showing your songs from last time. Getting them ready.');
  assert.deepEqual(classes, { waking: false, remembered: true });
  assert.equal(world.$('nowTitle').textContent, 'Ready to mix');
  world.drawLibraryStatus('failed');
  assert.equal(world.$('wakeBar').hidden, true);
  world.drawLibraryStatus('ready');
  assert.deepEqual(classes, { waking: false, remembered: false });
});

test('logging out forgets the remembered library on this phone', async () => {
  const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8'), removed = [], handlers = {};
  const world = { API: '', fetch: async () => ({ ok: true }), location: { replace() {} }, toast() {}, storeKey: k => `edge1:ann:${k}`,
    localStorage: { removeItem: k => removed.push(k) }, $: id => (handlers[id] ??= {}) };
  vm.createContext(world);
  vm.runInContext(html.slice(html.indexOf('$("logout").onclick'), html.indexOf('// ---------- mix ----------')), world);
  await world.$('logout').onclick();
  assert.deepEqual(removed, ['edge1:ann:library']);
});
