const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

function library({ deletionFails = false } = {}) {
  const elements = new Map();
  const element = id => {
    if (!elements.has(id)) elements.set(id, { value: 'song', dataset: {}, classList: { toggle() {} } });
    return elements.get(id);
  };
  const world = {
    $: element, window: {}, tracks: [{ id: 'track', youtube_id: 'video' }], incoming: [{ id: 'video' }],
    mixState: () => ({ running: false }), saveIncoming() {}, refresh() {}, toast() {},
    swipeable() {}, songName: t => ({ title: t.title ?? '', artist: '' }),
    fetch: async (_, options) => options?.method === 'DELETE'
      ? { ok: !deletionFails, status: deletionFails ? 500 : 200, json: async () => ({}) }
      : { ok: true, json: async () => [{ id: 'video', in_library: false }], headers: { get: () => null } },
  };
  world.libraryState ??= 'ready'; world.jamState ??= 'ready';
  world.accountFetch ??= (...args) => world.fetch(...args);
  vm.createContext(world);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'library.js'), 'utf8').split('\n').find(line => line.startsWith('const youtubeIds =')), world);
  const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
  vm.runInContext(html.slice(html.indexOf('let libEditing'), html.indexOf('// ---------- jam ----------')), world);
  vm.runInContext('drawLibrary = () => {}; dl[dlKey("video")] = { status: "done" }; yt.results = [{ id: "video", in_library: true }];', world);
  return { world, element, run: code => vm.runInContext(code, world) };
}

test('fresh search reconciles completed downloads with current membership', async () => {
  const l = library();
  await l.run('findOnYouTube()');
  assert.match(l.run('ytButton(yt.results[0])'), /data-add="video"/);
  assert.equal(l.run('dl[dlKey("video")]'), undefined);
});

for (const deletionFails of [false, true]) {
  test(`song deletion ${deletionFails ? 'preserves state on failure' : 'allows adding it again without reloading'}`, async () => {
    const l = library({ deletionFails });
    await l.element('songs').onclick({ preventDefault() {}, target: { closest: selector => selector === 'button[data-del]' ? { dataset: { del: 'track' } } : null } });
    assert.equal(l.run('yt.results[0].in_library'), deletionFails);
    assert.equal(l.run('incoming.length'), deletionFails ? 1 : 0);
    assert.equal(l.run('dl[dlKey("video")]?.status'), deletionFails ? 'done' : undefined);
    assert.equal(/data-add="video"/.test(l.run('ytButton(yt.results[0])')), !deletionFails);
  });
}

for (const jam of ['', 'shared']) {
  test(`download polling follows the ${jam ? 'jam' : 'library'} destination`, async () => {
    const l = library(), urls = [];
    Object.assign(l.world, {
      API: '', loadTracks: async () => true, incoming: [],
      showSetlist() {}, drawSet() {}, drawJam() {}, drawShapes() {}, tick() {}, offerResume() {},
      fetch: async url => {
        urls.push(url);
        return { json: async () => [{ id: 'video', status: 'done', jam }] };
      },
    });
    l.world.window.jamCode = jam;
    l.run('dl[dlKey("video")] = { status: "queued", jam: window.jamCode ?? "" };');
    const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
    l.run(html.slice(html.indexOf('async function refresh()'), html.indexOf('const gatedControls =')));
    await l.world.refresh();
    assert.deepEqual(urls, [`/api/youtube/downloads?jam=${jam}`]);
    assert.equal(l.run('dl[dlKey("video")].status'), 'done');
  });
}

test('switching into a jam keeps library progress separate and polls both destinations', async () => {
  const l = library(), urls = [];
  Object.assign(l.world, {
    API: '', loadTracks: async () => true, incoming: [],
    showSetlist() {}, drawSet() {}, drawJam() {}, drawShapes() {}, tick() {}, offerResume() {},
    post: async (_, body) => ({ ok: true, json: async () => ({ ...body, status: 'queued' }) }),
    fetch: async url => {
      urls.push(url);
      const jam = new URL(url, 'https://test').searchParams.get('jam');
      return { json: async () => [{ id: 'video', status: 'done', jam }] };
    },
  });
  l.run('dl[dlKey("video", "")] = { status: "downloading", jam: "", progress: 0.5 }; yt.results[0].in_library = false;');
  l.world.window.jamCode = 'shared';
  assert.match(l.run('ytButton(yt.results[0])'), /data-add="video"/);
  await l.run('addFromYouTube(yt.results)');
  const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
  l.run(html.slice(html.indexOf('async function refresh()'), html.indexOf('const gatedControls =')));
  await l.world.refresh();
  assert.deepEqual(urls, ['/api/youtube/downloads?jam=', '/api/youtube/downloads?jam=shared']);
  assert.equal(l.run('dl[dlKey("video", "")].status'), 'done');
  assert.equal(l.run('dl[dlKey("video", "shared")].status'), 'done');
});

for (const jam of ['', 'shared']) {
  for (const outcome of ['http', 'network', 'accepted']) {
    test(`main Add keeps ${jam || 'library'} requests retryable after ${outcome}`, async () => {
      const l = library();
      l.world.window.jamCode = jam;
      l.world.addIncoming = () => {};
      l.world.post = async () => {
        if (outcome === 'network') throw new Error('offline');
        return { ok: outcome === 'accepted', json: async () => outcome === 'accepted'
          ? { id: 'video', jam, status: 'queued' } : { detail: 'bucket down' } };
      };
      l.run('yt.results[0].in_library = false;');
      await l.run('addFromYouTube(yt.results)');
      assert.equal(l.run('dl[dlKey("video")].status'), outcome === 'accepted' ? 'queued' : 'error');
      const button = l.run('ytButton(yt.results[0])');
      if (outcome === 'accepted') assert.match(button, /disabled/);
      else { assert.match(button, /data-add="video"/); assert.match(button, /Retry/); }
    });
  }
}

function recovery() {
  const l = library(), posts = [];
  l.run('delete dl[dlKey("video", "")];');
  Object.assign(l.world, {
    API: '', tracks: [], loadTracks: async () => true,
    showSetlist() {}, drawSet() {}, drawJam() {}, drawShapes() {}, tick() {}, offerResume() {},
    addIncoming() {},
    fetch: async () => ({ json: async () => [] }),
    post: async (_, body) => { posts.push(body); return { ok: true, json: async () => ({ ...body, status: 'queued' }) }; },
  });
  const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
  l.run(html.slice(html.indexOf('async function refresh()'), html.indexOf('const gatedControls =')));
  return { ...l, posts };
}

test('a download forgotten after restart is resubmitted', async () => {
  const l = recovery();
  l.run('dl[dlKey("video", "")] = { id: "video", status: "downloading", jam: "" };');
  await l.world.refresh();
  assert.equal(l.posts.length, 1);
  assert.equal(l.run('dl[dlKey("video", "")].status'), 'queued');
});

for (const present of [false, true]) {
  test(`expired jam progress ${present ? 'recognizes a song already in the jam' : 'offers Retry'}`, async () => {
    const l = recovery();
    l.world.incoming = [];
    l.world.window.jamCode = 'shared';
    l.world.window.jamSongs = present ? [{ id: 'track', youtube_id: 'video' }] : [];
    l.run('dl[dlKey("video", "shared")] = { id: "video", status: "queued", jam: "shared" }; yt.results[0].in_library = false;');
    await l.world.refresh();
    assert.equal(l.run('dl[dlKey("video", "shared")].status'), present ? 'done' : 'error');
    assert.match(l.run('ytButton(yt.results[0])'), present ? /In the jam/ : /Retry/);
    assert.equal(l.posts.length, 0, 'jam requests need an explicit retry');
  });
}

test('expired jam progress cannot overwrite a newly accepted Add', async () => {
  const l = recovery();
  l.world.incoming = [];
  l.world.window.jamCode = 'shared';
  l.run('dl[dlKey("video", "shared")] = { id: "video", status: "queued", jam: "shared" };');
  let finish;
  l.world.fetch = () => new Promise(resolve => { finish = () => resolve({ json: async () => [] }); });
  const polling = l.world.refresh();
  await new Promise(setImmediate);
  await l.run('addFromYouTube([{id: "video"}], "shared")');
  finish();
  await polling;
  assert.equal(l.run('dl[dlKey("video", "shared")].status'), 'queued');
});

for (const pending of [false, true]) {
  test(`an old progress response preserves a ${pending ? 'submitting' : 'newly accepted'} retry`, async () => {
    const l = recovery();
    l.world.incoming = [];
    l.world.window.jamCode = 'shared';
    l.run('dl[dlKey("video", "shared")] = { id: "video", status: "queued", jam: "shared" };');
    let finishPoll, finishAdd;
    l.world.fetch = () => new Promise(resolve => { finishPoll = () => resolve({ json: async () => [
      { id: 'video', jam: 'shared', status: 'error', error: 'Earlier attempt failed' },
    ] }); });
    if (pending) l.world.post = (_, body) => new Promise(resolve => {
      finishAdd = () => resolve({ ok: true, json: async () => ({ ...body, status: 'queued' }) });
    });
    const polling = l.world.refresh();
    await new Promise(setImmediate);
    const adding = l.run('addFromYouTube([{id: "video"}], "shared")');
    if (!pending) await adding;
    finishPoll();
    await polling;
    assert.equal(l.run('dl[dlKey("video", "shared")].status'), pending ? 'submitting' : 'queued');
    if (pending) { finishAdd(); await adding; }
  });
}

for (const status of ['error', 'done']) {
  test(`recovery preserves a download marked ${status}`, async () => {
    const l = recovery();
    l.run(`dl[dlKey("video", "")] = { id: "video", status: "${status}", jam: "" };`);
    await l.world.refresh();
    assert.equal(l.posts.length, 0);
    assert.equal(l.run('dl[dlKey("video", "")].status'), status);
  });
}

test('recovery does not repeat an Add whose request is still in flight', async () => {
  const l = recovery();
  let finish;
  l.world.post = (_, body) => {
    l.posts.push(body);
    return new Promise(resolve => { finish = () => resolve({ ok: true, json: async () => ({ ...body, status: 'queued' }) }); });
  };
  const adding = l.run('addFromYouTube([{id: "video"}], "")');
  const polling = l.world.refresh();
  await new Promise(setImmediate);
  assert.equal(l.posts.length, 1);
  finish();
  await Promise.all([adding, polling]);
});

test('an old progress response does not repeat an Add completed while polling', async () => {
  const l = recovery();
  l.run('delete dl[dlKey("video", "")];');
  let finish;
  l.world.fetch = () => new Promise(resolve => { finish = () => resolve({ json: async () => [] }); });
  const polling = l.world.refresh();
  await new Promise(setImmediate);
  await l.run('addFromYouTube([{id: "video"}], "")');
  finish();
  await polling;
  assert.equal(l.posts.length, 1);
});

test('concurrent recovery requests resubmit a missing download only once', async () => {
  const l = recovery();
  l.run('dl[dlKey("video", "")] = { id: "video", status: "downloading", jam: "" };');
  await Promise.all([l.world.refresh(), l.world.refresh()]);
  assert.equal(l.posts.length, 1);
});

test('failed recovery becomes an explicit error instead of retrying every poll', async () => {
  const l = recovery();
  l.world.post = async (_, body) => {
    l.posts.push(body);
    return { ok: false, json: async () => ({ detail: 'Try again later' }) };
  };
  await l.world.refresh();
  await l.world.refresh();
  assert.equal(l.posts.length, 1);
  assert.equal(l.run('dl[dlKey("video", "")].status'), 'error');
});

// Row 8: a song stays "on its way", with a ring and no tick box, until it can play; then it lands.
function shelf() {
  const els = new Map(), drawn = {};
  const el = id => {
    if (!els.has(id)) els.set(id, { id, value: '', hidden: false, textContent: '', dataset: {}, classList: { toggle() {} }, querySelectorAll: () => [] });
    return els.get(id);
  };
  const world = {
    $: el, window: { jamBy: new Set() }, tracks: [], incoming: [{ id: 'yt1', title: 'Oleku' }], excluded: new Set(),
    mixState: () => ({ running: false }), saveIncoming() {}, refresh() {}, toast() {}, swipeable() {}, inMix() {},
    songName: t => ({ title: t.title ?? '', artist: t.artist ?? '' }), plannable: t => !!t.analysis?.camelot && t.status !== 'error',
    swipeRow: (list, id, edit, back, row) => row, setTimeout() {}, Date,
    draw: (e, html) => { drawn[e.id] = html; }, esc: x => String(x), plainError: x => x,
  };
  world.libraryState ??= 'ready'; world.jamState ??= 'ready';
  world.accountFetch ??= (...args) => world.fetch(...args);
  vm.createContext(world);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'library.js'), 'utf8').split('\n').find(line => line.startsWith('const youtubeIds =')), world);
  const html = fs.readFileSync(path.join(__dirname, '..', 'index.html'), 'utf8');
  vm.runInContext(html.slice(html.indexOf('let libEditing'), html.indexOf('// ---------- jam ----------')), world);
  return { world, drawn, run: code => vm.runInContext(code, world) };
}

test('a song waits on its way with a ring, then lands in your songs ticked and glowing', () => {
  const s = shelf();
  s.run('drawLibrary()');
  assert.match(s.drawn.onWay, /data-ring="y:yt1"/, 'downloading: a ring');
  assert.doesNotMatch(s.drawn.onWay, /checkbox|Finding|Downloading/, 'no tick box and no step words');

  s.run('tracks.push({ id: "t1", youtube_id: "yt1", title: "Oleku", artist: "Ice Prince", status: "analysing" }); drawLibrary()');
  assert.match(s.drawn.onWay, /data-ring="t:t1"/, 'downloaded but not playable yet: still on its way');
  assert.doesNotMatch(s.drawn.songs, /Oleku/);

  s.run('Object.assign(tracks[0], { status: "planned", analysis: { camelot: "8A" } }); drawLibrary()');
  assert.doesNotMatch(s.drawn.onWay, /Oleku/, 'playable: it leaves On their way');
  assert.match(s.drawn.songs, /class="item song landed"/, 'and lands with the glow');
  assert.match(s.drawn.songs, /data-tick="t1" class="pop"\s+checked/, 'ticked, with the tick box popping in');

  s.run('landed.set("t1", Date.now() - 2000); drawLibrary()');
  assert.doesNotMatch(s.drawn.songs, /landed|pop/, 'the glow happens once');
});

test('the ring only moves forward, carries over from download to song, and never finishes by itself', () => {
  const s = shelf();
  s.run('dl[dlKey("yt1", "")] = { status: "downloading", progress: 1 }');
  const downloaded = s.run('ringAt("y:yt1")');
  s.run('tracks.push({ id: "t1", youtube_id: "yt1", status: "queued" }); ringSince["t:t1"] = { queued: Date.now() - 600000 }');
  const late = s.run('ringAt("t:t1")');
  assert.ok(late >= downloaded, `the song's ring starts where its download's ended: ${late} < ${downloaded}`);
  assert.ok(late < 1, `even ten minutes in, it hasn't finished: ${late}`);
  s.run('tracks[0].status = "error"; for (const k in ringSince) delete ringSince[k]');
  assert.ok(s.run('ringAt("t:t1")') >= late, 'it never goes backwards');
});

test('retrying a download starts a fresh progress ring and timing', async () => {
  const s = shelf();
  let now = 1000;
  Object.assign(s.world, {
    Date: { now: () => now }, addIncoming() {},
    post: async (_, body) => ({ ok: true, json: async () => ({ ...body, status: 'finding' }) }),
  });
  s.run('drawLibrary = () => {}; dl[dlKey("yt1", "")] = { status: "finding" }; ringAt("y:yt1")');
  now += 60000;
  s.run('ringAt("y:yt1"); dl[dlKey("yt1", "")].status = "saving"');
  assert.equal(s.run('ringAt("y:yt1")'), .62);
  s.run('dl[dlKey("yt1", "")].status = "error"');
  await s.run('addFromYouTube([{ id: "yt1" }], "")');
  assert.equal(s.run('ringAt("y:yt1")'), 0);
  now += 1000;
  assert.ok(s.run('ringAt("y:yt1")') > 0);
  assert.ok(s.run('ringAt("y:yt1")') < .1);
});

test('deleting a song clears progress for its download and processing attempt', async () => {
  const l = library();
  let now = 1000;
  l.world.Date = { now: () => now };
  l.run('tracks[0].status = "planned"; ringAt("t:track"); ringAt("y:video")');
  now += 60000;
  assert.ok(l.run('ringAt("t:track")') > .8);
  await l.run('deleteSong("track")');
  l.run('dl[dlKey("video", "")] = { status: "finding" }; tracks[0].status = "queued"');
  assert.equal(l.run('ringAt("y:video")'), 0);
  assert.equal(l.run('ringAt("t:track")'), .65);
});

test('a dropped connection on Add to jam clears "Adding" and says why', async () => {
  const l = library(), said = [];
  Object.assign(l.world, { post: async () => { throw new TypeError('Failed to fetch'); }, toast: m => said.push(m) });
  l.world.window.jamCode = 'shared'; l.world.window.jam = { host: 'ann' };
  await l.element('songs').onclick({ preventDefault() {}, target: { closest: s => s === 'button[data-jamadd]' ? { dataset: { jamadd: 'track' } } : null } });
  assert.equal(l.run('jamAdding.size'), 0, 'not stuck on Adding');
  assert.match(said.at(-1), /Couldn't reach mydj/);
});

test('a dropped connection on Delete brings a swiped row back in both lists', async () => {
  const l = library(), said = [];
  Object.assign(l.world, { fetch: async () => { throw new TypeError('Failed to fetch'); }, toast: m => said.push(m) });
  l.element('songs').dataset.html = l.element('onWay').dataset.html = 'drawn with the row swiped away';
  await l.run('deleteSong("track")');
  assert.equal(l.element('songs').dataset.html, '', 'your songs redraw');
  assert.equal(l.element('onWay').dataset.html, '', 'and so does On their way');
  assert.match(said.at(-1), /Couldn't reach mydj/);
  assert.equal(l.run('incoming.length'), 1, 'nothing was forgotten: the song was never deleted');
});

test('account switch between the library response and saved queue retry cannot submit the queue as the new user', async () => {
  const l = recovery(), accepted = [], attempted = [], navigation = [];
  Object.assign(l.world, {
    me: 'ann', identityVerified: true,
    location: { reload: () => navigation.push('reload') },
    libraryStatus: state => { l.world.libraryState = state; },
    fetch: async (url, options) => {
      if (options?.method === 'POST') {
        attempted.push(options);
        if (options.headers['X-Mydj-Account'] !== 'bob')
          return { ok: false, status: 409, headers: { get: () => 'bob' }, json: async () => ({ detail: 'Account changed' }) };
        accepted.push(JSON.parse(options.body));
      }
      return { ok: true, headers: { get: () => null }, json: async () => [] };
    },
  });
  const shared = fs.readFileSync(path.join(__dirname, '..', 'library.js'), 'utf8');
  l.run(shared.slice(shared.indexOf('async function accountFetch('), shared.indexOf('async function boundedFetch(')));
  l.world.post = (url, body) => l.world.accountFetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  await l.world.refresh();
  assert.equal(attempted.length, 1);
  assert.equal(attempted[0].headers['X-Mydj-Account'], 'ann');
  assert.deepEqual(accepted, []);
  assert.deepEqual(navigation, ['reload']);
  assert.equal(l.run('incoming.length'), 1);
});

test('an imported alias is not resubmitted by saved-queue recovery', async () => {
  const l = recovery();
  l.world.tracks = [{ id: 'track', youtube_id: 'canonical', youtube_ids: ['video', 'canonical'] }];
  await l.world.refresh();
  assert.equal(l.posts.length, 0);
});

test('alias rings carry forward and a ready alias lands without a duplicate pending row', () => {
  const s = shelf();
  s.run('drawLibrary(); ringMax["y:yt1"] = .94; tracks.push({ id: "t1", youtube_id: "canonical", youtube_ids: ["yt1", "canonical"], title: "Oleku", status: "queued" }); drawLibrary()');
  assert.doesNotMatch(s.drawn.onWay, /data-ring="y:yt1"/);
  assert.match(s.drawn.onWay, /data-ring="t:t1"/);
  assert.equal(s.run('ringAt("t:t1")'), .94);
  s.run('Object.assign(tracks[0], { status: "ready", analysis: { camelot: "8A" } }); drawLibrary()');
  assert.match(s.drawn.songs, /class="item song landed"/);
  assert.equal(s.run('waited.has("yt1")'), false);
  assert.equal(s.run('waited.has("t1")'), false);
});

test('deleting an aliased track clears every library alias while preserving jam progress', async () => {
  const l = library();
  l.run('tracks[0].youtube_id = "canonical"; tracks[0].youtube_ids = ["video", "canonical"]; incoming.push({id: "canonical"}, {id: "unrelated"}); yt.results.push({id: "canonical", in_library: true}); firstPlay = {youtubeId: "video", phase: "armed"}; dl[dlKey("canonical", "")] = {status: "done"}; dl[dlKey("video", "shared")] = {status: "done"}; waited.add("video"); waited.add("canonical"); waited.add("track"); landed.set("track", Date.now()); ringMax["y:video"] = .9; ringMax["y:canonical"] = .8;');
  await l.run('deleteSong("track")');
  assert.equal(l.run('firstPlay'), null);
  assert.deepEqual(JSON.parse(l.run('JSON.stringify(incoming)')), [{ id: 'unrelated' }]);
  assert.equal(l.run('yt.results.every(result => !result.in_library)'), true);
  assert.equal(l.run('dl[dlKey("video", "")]'), undefined);
  assert.equal(l.run('dl[dlKey("canonical", "")]'), undefined);
  assert.equal(l.run('dl[dlKey("video", "shared")].status'), 'done');
  assert.equal(l.run('waited.size + landed.size + Object.keys(ringMax).length'), 0);
});

test('bench preparing shows the alias track status without submitting another download', async () => {
  const box = {}, requested = [];
  const world = { libraryState: 'ready', API: '', incoming: [{ id: 'original', title: 'Song' }],
    tracks: [{ id: 'track', youtube_id: 'canonical', youtube_ids: ['original', 'canonical'], status: 'splitting' }],
    document: { getElementById: () => box }, esc: String,
    accountFetch: async url => { requested.push(url); return { json: async () => [] }; },
  };
  vm.createContext(world);
  vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'library.js'), 'utf8').split('\n').find(line => line.startsWith('const youtubeIds =')), world);
  const bench = fs.readFileSync(path.join(__dirname, '..', 'bench.html'), 'utf8');
  vm.runInContext(bench.slice(bench.indexOf('async function showPreparing()'), bench.indexOf('// ---------- jam ----------')), world);
  await world.showPreparing();
  assert.match(box.innerHTML, /Song · splitting/);
  assert.deepEqual(requested, ['/api/youtube/downloads']);
});

for (const deletionFails of [false, true]) {
  test(`bench deletion ${deletionFails ? 'keeps pending aliases on failure' : 'forgets every pending alias on success'}`, async () => {
    const world = { t: { id: 'track', title: 'Song', youtube_id: 'canonical', youtube_ids: ['original', 'canonical'] },
      incoming: [{ id: 'original' }, { id: 'canonical' }, { id: 'unrelated' }], window: {},
      confirm: () => true, alert() {}, refresh() {}, saveIncoming() {},
      accountFetch: async () => ({ ok: !deletionFails, status: deletionFails ? 500 : 200, json: async () => ({}) }),
    };
    vm.createContext(world);
    vm.runInContext(fs.readFileSync(path.join(__dirname, '..', 'library.js'), 'utf8').split('\n').find(line => line.startsWith('const youtubeIds =')), world);
    const bench = fs.readFileSync(path.join(__dirname, '..', 'bench.html'), 'utf8');
    const start = bench.indexOf('async e => {', bench.indexOf('if (!jamming) tr.querySelector("button.del").onclick'));
    const end = bench.indexOf('\n    };', start) + '\n    }'.length;
    const handler = vm.runInContext(`(${bench.slice(start, end)})`, world);
    await handler({ stopPropagation() {} });
    assert.deepEqual(world.incoming.map(i => i.id), deletionFails ? ['original', 'canonical', 'unrelated'] : ['unrelated']);
  });
}
