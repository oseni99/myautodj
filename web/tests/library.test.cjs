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
  vm.createContext(world);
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
    l.run(html.slice(html.indexOf('async function refresh()'), html.lastIndexOf('refresh();')));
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
  l.run(html.slice(html.indexOf('async function refresh()'), html.lastIndexOf('refresh();')));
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
  l.run(html.slice(html.indexOf('async function refresh()'), html.lastIndexOf('refresh();')));
  return { ...l, posts };
}

test('a download forgotten after restart is resubmitted', async () => {
  const l = recovery();
  l.run('dl[dlKey("video", "")] = { id: "video", status: "downloading", jam: "" };');
  await l.world.refresh();
  assert.equal(l.posts.length, 1);
  assert.equal(l.run('dl[dlKey("video", "")].status'), 'queued');
});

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
