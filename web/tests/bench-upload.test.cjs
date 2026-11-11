const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const html = fs.readFileSync(path.join(__dirname, '../bench.html'), 'utf8');
const source = html.slice(html.indexOf('async function upload(files)'), html.indexOf('async function refresh()'));

function bench(replies) {
  const messages = [], requests = [];
  let refreshed = 0;
  const world = {
    libraryState: 'ready', API: '',
    FormData: class { append(name, file) { this.file = file; } },
    accountFetch: async (url, options) => {
      requests.push(options.body.file.name);
      const reply = replies.shift();
      if (reply instanceof Error) throw reply;
      return reply;
    },
    alert: message => messages.push(message),
    refresh: () => { refreshed++; },
  };
  vm.createContext(world);
  vm.runInContext(source, world);
  return { world, messages, requests, refreshed: () => refreshed };
}

test('upload shows the rejected filename and server explanation, then uploads the next file', async () => {
  const p = bench([
    { ok: false, status: 400, json: async () => ({ detail: 'Songs must be 10 minutes or shorter.' }) },
    { ok: true },
  ]);
  await p.world.upload([{ name: 'Long.wav', type: 'audio/wav' }, { name: 'Good.mp3', type: 'audio/mpeg' }]);
  assert.equal(p.messages.length, 1);
  assert.match(p.messages[0], /Long\.wav/);
  assert.match(p.messages[0], /10 minutes or shorter/);
  assert.deepEqual(p.requests, ['Long.wav', 'Good.mp3']);
  assert.equal(p.refreshed(), 1);
});

test('connection failures show the failed filename and do not stop the remaining uploads', async () => {
  const p = bench([new Error('Connection lost'), { ok: true }]);
  await p.world.upload([{ name: 'Lost.mp3', type: 'audio/mpeg' }, { name: 'Good.wav', type: 'audio/wav' }]);
  assert.equal(p.messages.length, 1);
  assert.match(p.messages[0], /Lost\.mp3/);
  assert.match(p.messages[0], /Connection lost/);
  assert.deepEqual(p.requests, ['Lost.mp3', 'Good.wav']);
  assert.equal(p.refreshed(), 1);
});

test('a non-JSON upload failure shows an actionable fallback', async () => {
  const p = bench([{ ok: false, status: 503, json: async () => { throw new Error('not JSON'); } }]);
  await p.world.upload([{ name: 'Song.flac', type: 'audio/flac' }]);
  assert.equal(p.messages.length, 1);
  assert.match(p.messages[0], /Song\.flac/);
  assert.match(p.messages[0], /try again/i);
});
