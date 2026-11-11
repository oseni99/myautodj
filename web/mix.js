// Auto-mix: plays the ticked songs in tempo order and blends each into the
// next with a stem transition. Uses ctx, tracks, STEMS, fmt, esc, plannable, seen and excluded from index.html.
//
// Tempo rides: each song's stems are rendered by the helper along a tempo
// curve with key lock (pitch unchanged). The outgoing song eases toward a
// shared tempo before the blend; the incoming song starts at that tempo and
// settles back to its own. Ride and settle each take up to a third of the song.
(() => {
  const BLEND_BARS = 16;   // length of a full stem blend (blendShape may halve it)
  const TARGET_LUFS = -9;   // every song is turned up or down to this loudness (boost capped at +6 dB)
  window.boostDb = t => Math.min(6, TARGET_LUFS - t.analysis.lufs);
  // The beat layer stays out of a song that already peaks past +3.5 dB after its
  // boost: it's pushing the soft clipper, and more drums only distort it.
  window.layerFits = t => t.analysis.true_peak == null || t.analysis.true_peak + boostDb(t) <= 3.5;
  // A drum stem louder than -18 dB already carries the groove (most Afrobeats sit at -11 to -17):
  // extra percussion, risers and bridge rolls on top of it only clutter it.
  window.drumsEnough = t => (t.analysis.drums_db ?? -99) > -18;
  // Bars a transition runs after the exit downbeat.
  const tail = (style, blendBars) => ({ blend: blendBars, reset: 4, fade: 8 })[style];
  // Bars a song takes to ride to (or settle from) a shared tempo. At most 32, and at most a third of the song.
  const rideBars = t => Math.max(4, Math.min(32, 4 * Math.floor(playable(t) / 3 / bar(t) / 4)));

  const master = ctx.createDynamicsCompressor(); // stops two songs together from clipping
  master.threshold.value = -6; master.ratio.value = 8;
  // The compressor is too slow for single drum hits, so a soft clipper is the last
  // stage. It leaves anything below 0.8 untouched and rounds peaks toward 1 instead
  // of clipping them flat.
  const ceiling = ctx.createWaveShaper(), pre = ctx.createGain();
  pre.gain.value = 0.5; // the curve spans inputs -2..2
  ceiling.curve = Float32Array.from({ length: 4097 }, (_, i) => {
    const x = 4 * i / 4096 - 2, a = Math.abs(x);
    return Math.sign(x) * (a < 0.8 ? a : 0.8 + 0.2 * Math.tanh((a - 0.8) / 0.2));
  });
  ceiling.oversample = "4x";
  master.connect(pre).connect(ceiling).connect(ctx.destination);

  const cache = new Map();
  const completed = new Set(), retiring = new Set();
  const echoes = new Set();
  let plan = [], current = null, currentIdx = 0, next = null, decks = [], timers = [], running = false, lateTimer = null, paused = false, startId = 0;
  let warming = null;  // id of a song playing from its original while it's still being prepared (warmStart)

  const $ = id => document.getElementById(id);
  // Run `fn` at `time` on the audio clock, which stands still while the mix is
  // paused (a wall-clock timer would fire mid-pause). Returns a handle for `cancel`.
  const at = (time, fn) => { const job = { time, fn }; timers.push(job); return job; };
  const cancel = job => { timers = timers.filter(j => j !== job); };
  setInterval(() => {
    const due = timers.filter(j => j.time <= ctx.currentTime);
    timers = timers.filter(j => j.time > ctx.currentTime);
    due.forEach(j => j.fn());
  }, 50);
  const bar = t => 240 / t.analysis.bpm;
  // Drop the extension, site tags like "(JustNaija.com)" and video IDs like "[7EgcG5Jy-yI]".
  const name = t => t.title.replace(/\.[^.]+$/, "").replace(/\(.*?\)/g, "").replace(/\[[\w-]{8,}\]/g, "").replace(/[-_]+/g, " ").replace(/\s+/g, " ").trim();

  // Linear interpolation over [x, y] pairs sorted by x.
  function interp(k, x) {
    if (x <= k[0][0]) return k[0][1];
    for (let i = 1; i < k.length; i++)
      if (x < k[i][0]) return k[i - 1][1] + (k[i][1] - k[i - 1][1]) * (x - k[i - 1][0]) / (k[i][0] - k[i - 1][0]);
    return k[k.length - 1][1];
  }

  // How much singing an exit at downbeat `t` would cut off, 0..1. For a blend, it's
  // what is still sung while A's vocals fade over the blend's second quarter (bars
  // 4–8 of 16), weighted by how far they've faded. For an echo-out, it's the singing
  // on beats 3–4, where A's vocals fade out under the echo.
  function vocalCut(a, t, style, blendBars) {
    const v = a.vocal_beats, j = a.beats.findIndex(x => x > t - 0.05);
    if (style === "reset") return 0.6 * (v[j + 2] ?? 1) + 0.4 * (v[j + 3] ?? 1);
    if (style === "fade") return v.slice(j, j + 16).reduce((x, y) => x + y, 0) / 16; // A's singer fades over bars 1–4
    const n = blendBars; // beats in a quarter of the blend
    let cut = 0;
    for (let i = 0; i < n; i++) cut += (v[j + n + i] ?? 1) * (i + 0.5) / n;
    return cut / (n / 2);
  }

  // Where to start mixing out. Start from the analysed exit, kept inside the stem
  // window and no earlier than `min`, then move to a nearby downbeat where the singer
  // won't be cut off mid-word (phrase starts preferred, up to ~48 s earlier at any tempo).
  function exitPoint(t, style, min, blendBars = BLEND_BARS) {
    const a = t.analysis, b = bar(t), need = tail(style, blendBars) * b;
    const limit = playable(t) - 1;
    let ex = a.exit?.time;
    const capped = ex != null;
    if (ex == null || ex + need > limit) {
      const fits = a.phrases.map(p => p.start).filter(s => s > 30 && s + need <= limit);
      ex = fits.length ? fits[fits.length - 1] : Math.max(0, limit - need);
    }
    ex = Math.max(ex, min);
    if (!a.vocal_beats) return ex;
    // A long song's exit is already the latest under the cap; a short one may go to its outro.
    const hi = capped ? ex : limit - tail(style, blendBars) * b;
    const k0 = a.downbeats.findIndex(x => x > ex - 0.05);
    let best = ex, score = vocalCut(a, ex, style, blendBars);
    a.downbeats.forEach((d, k) => {
      if (d < Math.max(30, min, ex - 48) || d > hi) return;
      const sc = vocalCut(a, d, style, blendBars) + (k < k0 ? 0.015 : 0.005) * Math.abs(k - k0) + (k % 8 ? k % 4 ? 0.25 : 0.1 : 0);
      if (sc < score) { best = d; score = sc; }
    });
    return best;
  }
  const entryPoint = t => t.analysis.downbeats[0] ?? 0;
  // After an echo-out the next song comes in on its own, so skip a quiet
  // intro and drop in on the first full-energy phrase in its first minute.
  const dropIn = t => t.analysis.phrases.find(p => p.energy >= 0.5 && p.start <= 64)?.start ?? entryPoint(t);

  // ---------- planning ----------
  // Work out every song's tempo curve up front, since each depends on its neighbours.
  // `live` ({ prev, keep, from }): replanning a running mix. The first `keep` songs
  // stay as planned in `prev`, as does how song `keep` comes in; if that song is
  // playing at position `from`, its exit (and ride) can't start before then.
  function makePlan(order, live) {
    const p = order.map(t => ({ t, entry: entryPoint(t), rin: 1, rout: 1 }));
    for (let i = 0; i + 1 < p.length; i++) {
      // B may line up in half or double time (f): its tempo × f is what meets A's.
      const bpmA = p[i].t.analysis.bpm, { f } = tempoMatch(p[i].t, p[i + 1].t), bpmB = p[i + 1].t.analysis.bpm * f;
      if (p[i].t.analysis.groove === false || p[i + 1].t.analysis.groove === false) {
        // With a loose tempo or no real drums there's nothing to beat-match, so crossfade.
        p[i].style = "fade";
      } else if (Math.abs(Math.log(bpmB / bpmA)) <= blendShape(p[i].t, p[i + 1].t).maxGap) {
        // Meet in the middle so neither song moves more than half the gap.
        const meet = Math.sqrt(bpmA * bpmB);
        Object.assign(p[i], { style: "blend", meet, rout: meet / bpmA, f, blendBars: blendShape(p[i].t, p[i + 1].t).bars });
        p[i + 1].rin = meet / bpmB;
      } else {
        // Too far apart to beat-match. Tempo rides would only make both songs sound
        // off, so echo out into the next song at its own tempo.
        p[i].style = "reset";
        p[i + 1].entry = dropIn(p[i + 1].t);
      }
    }
    if (live) {
      p.splice(0, live.keep, ...live.prev.slice(0, live.keep));
      const { entry, rin } = live.prev[live.keep];
      Object.assign(p[live.keep], { entry, rin });
    }
    p.forEach((s, i) => {
      if (i < live?.keep) return;
      const b = bar(s.t);
      s.inEnd = s.entry + (i > 0 ? tail(p[i - 1].style, p[i - 1].blendBars) * b : 0);
      s.settleEnd = s.rin === 1 ? s.inEnd : s.inEnd + rideBars(s.t) * b;
      // Play at least 8 bars after coming in, unless the song is too short for that.
      let min = Math.min(s.inEnd + 8 * b, playable(s.t) - 1 - tail(s.style, s.blendBars) * b);
      if (i === live?.keep && live.from != null && i + 1 < p.length) {
        const limit = playable(s.t) - 1, from = live.from;
        min = Math.max(min, from + (s.style === "blend" ? rideBars(s.t) : 0) * b);
        if (s.style === "blend" && exitPoint(s.t, "blend", min, s.blendBars) + s.blendBars * b > limit) {
          // There's no room left for a tempo ride, so echo out instead.
          Object.assign(s, { style: "reset", rout: 1 });
          Object.assign(p[i + 1], { rin: 1, entry: dropIn(p[i + 1].t) });
          min = Math.max(s.inEnd + 8 * b, from);
        }
        s.late = s.style !== "blend" && exitPoint(s.t, s.style, min) + tail(s.style) * b > limit; // the next song starts after this one ends
      }
      if (i === p.length - 1 || s.late) {
        s.end = playable(s.t);
        s.settleEnd = Math.min(s.settleEnd, s.end);
        s.curve = [[s.entry, s.rin], [s.inEnd, s.rin], [s.settleEnd, 1], [s.end, 1]];
      } else {
        s.exit = exitPoint(s.t, s.style, min, s.blendBars);
        s.rideStart = Math.max(s.exit - rideBars(s.t) * b, s.settleEnd);
        s.end = s.exit + tail(s.style, s.blendBars) * b;
        // A short song may still be settling when its ride starts, so go straight from rin to rout.
        s.curve = s.rideStart > s.settleEnd
          ? [[s.entry, s.rin], [s.inEnd, s.rin], [s.settleEnd, 1], [s.rideStart, 1], [s.exit, s.rout], [s.end, s.rout]]
          : [[s.entry, s.rin], [s.inEnd, s.rin], [s.exit, s.rout], [s.end, s.rout]];
      }
      s.curve = s.curve.filter((k, j, all) => j === 0 || k[0] > all[j - 1][0]);
    });
    return p;
  }
  const rateAt = (s, pos) => interp(s.curve, pos);

  // Stems for a planned song. They're the originals if its tempo never moves, or else
  // a key-locked render from the helper. `map` pairs buffer time with song position.
  const clipKey = s => s.t.id + JSON.stringify(s.curve);
  const rides = s => s.curve.some(k => k[1] !== 1);
  // The helper's render of a planned song, asked for once, so a render started ahead
  // (renderAhead) is the same request Play then waits on.
  const renders = new Map();
  function requestRender(s) {
    if (!renders.has(clipKey(s))) renders.set(clipKey(s), fetch(`/api/tracks/${s.t.id}/render`, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ start: s.entry, end: s.end, curve: s.curve }),
    }).then(r => r.ok ? r.json() : Promise.reject(new Error(`render failed (${r.status})`)))
      .catch(e => { renders.delete(clipKey(s)); throw e; }));
    return renders.get(clipKey(s));
  }
  async function decodeClip(urls, map) {
    const bufs = await Promise.all(STEMS.map(async st => ctx.decodeAudioData(await (await fetch(urls[st])).arrayBuffer())));
    return { bufs: Object.fromEntries(STEMS.map((st, i) => [st, bufs[i]])), map, inv: map.map(([o, p]) => [p, o]) };
  }
  const originalClip = t => decodeClip(t.stems, [[0, 0], [t.stem_seconds, t.stem_seconds]]);
  function loadClip(s) {
    const key = clipKey(s);
    if (!cache.has(key)) {
      const loading = (rides(s) ? requestRender(s).then(({ stems, map }) => decodeClip(stems, map)) : originalClip(s.t))
        .catch(error => {
          if (cache.get(key) === loading) { cache.delete(key); renders.delete(key); }
          throw error;
        });
      cache.set(key, loading);
    }
    return cache.get(key);
  }

  // ---------- decks ----------
  function startDeck(s, clip, when, pos, level) {
    const filter = ctx.createBiquadFilter();
    filter.type = "lowpass"; filter.frequency.value = 20000; filter.connect(master);
    const trim = ctx.createGain();
    trim.gain.value = s.t.analysis.lufs == null ? 1 : 10 ** (boostDb(s.t) / 20);
    trim.connect(filter);
    const bufOffset = interp(clip.inv, pos);
    // A low cut on the drums, which the DJ blend uses to take out the kick and keep the hats.
    const lowCut = ctx.createBiquadFilter();
    lowCut.type = "highpass"; lowCut.frequency.value = 10; lowCut.connect(trim);
    const d = { s, t: s.t, clip, when, bufOffset, srcs: [], gains: {}, keys: {}, filter, trim, lowCut };
    for (const st of STEMS) {
      const src = ctx.createBufferSource(); src.buffer = clip.bufs[st];
      const g = ctx.createGain(); g.gain.setValueAtTime(level, when);
      src.connect(g).connect(st === "drums" ? lowCut : trim); src.start(when, bufOffset);
      d.srcs.push(src); d.gains[st] = g; d.keys[st] = [[when, level]];
    }
    return d;
  }
  const posAt = (d, time) => interp(d.clip.map, time - d.when + d.bufOffset);
  const timeAt = (d, pos) => d.when + interp(d.clip.inv, pos) - d.bufOffset;
  const levelAt = (d, st, time) => interp(d.keys[st], time);

  // Hold a stem's level until `from`, then ramp to `value` by `to`.
  function fade(d, st, from, to, value) {
    const g = d.gains[st].gain, v = levelAt(d, st, from);
    g.setValueAtTime(v, from); g.linearRampToValueAtTime(value, to);
    d.keys[st].push([from, v], [to, value]);
  }

  // ---------- transitions ----------
  // Drums for a beat bridge into Bs. It takes the first 4 bars in a row of the
  // original drum stem that are each at least half as loud as the loudest of the next 16.
  // They play untouched at the song's own tempo, because stretched drums sounded rough.
  // Returns { buf, beats: buffer times of its 17 beats, gain, start: song time of its
  // first beat, where the song then drops in }, or null.
  async function loadBridge(Bs, clip) {
    const a = Bs.t.analysis, d = clip.bufs.drums.getChannelData(0), sr = clip.bufs.drums.sampleRate;
    const rmsOf = (buf, x, y) => { // every 16th sample is plenty to compare loudness
      let s = 0, n = 0;
      for (let j = Math.floor(x * sr); j < Math.min(buf.length, y * sr); j += 16) { s += buf[j] * buf[j]; n++; }
      return n ? Math.sqrt(s / n) : 0;
    };
    const down = a.downbeats.filter(x => x >= Bs.entry - 0.05).slice(0, 17);
    const loud = down.slice(0, -1).map((x, i) => rmsOf(d, interp(clip.inv, x), interp(clip.inv, down[i + 1])));
    // Four bars in a row that are all loud: trap beats often drop out for a bar.
    const top = Math.max(...loud), ok = r => r >= 0.5 * top;
    const run = loud.findIndex((r, j) => j + 4 <= loud.length && loud.slice(j, j + 4).every(ok));
    const i = run >= 0 ? run : loud.findIndex(ok), beats = a.beats.filter(x => x >= down[i] - 0.01).slice(0, 17);
    if (i < 0 || beats.length < 17) return null;
    try {
      const stems = ["hiphop", "rnb"].includes(genreOf(Bs.t)) ? "drums,bass" : "drums"; // hip-hop's 808 kick is in the bass stem
      const res = await fetch(`/api/tracks/${Bs.t.id}/slice?stem=${stems}&start=${beats[0]}&end=${beats[16] + 0.5}`);
      const buf = await ctx.decodeAudioData(await res.arrayBuffer()), times = beats.map(p => p - beats[0]);
      const rms = rmsOf(buf.getChannelData(0), times[0], times[14]);
      return rms > 1e-4 ? { buf, beats: times, gain: Math.min(8, 10 ** (-18 / 20) / rms), start: beats[0] } : null; // the bridge's limiter catches the peaks
    } catch { return null; }
  }

  // The first pause in A's singing between times `from` and `to`, as a one-beat
  // [start, end] to fade the vocal over, so it ends a line instead of cutting one.
  // With no pause in that window it fades across [from, to].
  function vocalPause(A, from, to) {
    const a = A.t.analysis, v = a.vocal_beats;
    if (!v) return [from, to];
    const p1 = posAt(A, to);
    for (let j = a.beats.findIndex(b => b >= posAt(A, from)); j >= 0 && a.beats[j + 1] < p1; j++)
      if (v[j] < 0.25) return [timeAt(A, a.beats[j]), timeAt(A, a.beats[j + 1])];
    return [from, to];
  }

  function planMix(A, Bs, clipB, drums) {
    const s = A.s, tRide = timeAt(A, s.rideStart), tExit = timeAt(A, s.exit);
    if (s.style === "blend") {
      // Both songs are at the shared tempo here, and A's exit downbeat meets B's first downbeat.
      const B = startDeck(Bs, clipB, tExit, Bs.entry, 0);
      // k(n): n sixteenths of the way through the blend (n bars when it's 16 bars long).
      const k = n => tExit + n * s.blendBars / 16 * 240 / s.meet;
      // Clashing keys: the two melodies never play together. A's singer is gone by bar 8,
      // and on that downbeat A's melody hands straight over to B's melody and singer,
      // along with the kick and bass.
      const clash = planOrder.keyCost(s.t.analysis.camelot, Bs.t.analysis.camelot) >= 0.6;
      const [vOut0, vOut1] = vocalPause(A, k(4), k(clash ? 8 : 10)); // A's singer leaves at the end of a line
      if ($("transition").value === "dj") {
        // The DJ blend never plays two kicks or two basslines, but the rest of the
        // drums overlap so one groove hands over to the other instead of switching.
        const cut = (d, from, to) => {
          d.lowCut.frequency.setValueAtTime(from, k(8)); d.lowCut.frequency.exponentialRampToValueAtTime(to, k(8.25));
        };
        B.lowCut.frequency.value = 300;      // B's hats and percussion only, no kick
        // B's percussion creeps in under A's groove. With clashing keys only for the last two
        // bars, since a drum stem carries a trace of its song's music.
        fade(B, "drums", k(clash ? 6 : 0), k(clash ? 8 : 4), 0.7);
        if (!clash) fade(B, "other", k(4), k(8), 0.5); // then B's melody
        fade(A, "vocals", vOut0, vOut1, 0);   // A's singer leaves before B's arrives
        cut(A, 10, 300);                      // bass swap on the downbeat, A's kick and bass out
        fade(A, "bass", k(8), k(8.25), 0);
        cut(B, 300, 10);                      // B's kick and bass in
        fade(B, "drums", k(8), k(8.25), 1);
        fade(B, "bass", k(8), k(8.25), 1);
        fade(A, "drums", k(8.25), k(clash ? 9 : 12), 0);  // A's hats carry on and fade under B's groove (briefly if the keys clash)
        fade(B, "other", k(8), clash ? k(8.25) : k(10), 1);
        fade(A, "other", clash ? k(7.75) : k(8), clash ? k(8) : k(12), 0);
        fade(B, "vocals", k(clash ? 8 : 12), k(clash ? 8.25 : 12.5), 1);
        A.srcs.forEach(src => src.stop(k(16) + 0.1));
        return { A, B, style: "blend", dj: true, clash, tRide, tExit, tIn: tExit, tSwap: k(8), end: k(16) };
      }
      // Only one groove plays at a time. B's melody arrives over A's beat, then
      // drums and bass swap together on a downbeat.
      if (!clash) fade(B, "other", k(0), k(4), 0.6); // B's melody creeps in under A
      fade(A, "vocals", vOut0, vOut1, 0);   // A's singer leaves before B's arrives
      fade(A, "drums", k(8), k(8.25), 0);   // groove swap on the downbeat, over one beat
      fade(A, "bass", k(8), k(8.25), 0);
      fade(B, "drums", k(8), k(8.25), 1);
      fade(B, "bass", k(8), k(8.25), 1);
      fade(B, "other", k(8), clash ? k(8.25) : k(10), 1);
      fade(A, "other", clash ? k(7.75) : k(8), clash ? k(8) : k(12), 0); // A's melody fades over B's beat
      fade(B, "vocals", k(clash ? 8 : 12), k(clash ? 8.25 : 12.5), 1); // B's singer only once A's is long gone
      A.srcs.forEach(src => src.stop(k(16) + 0.1));
      return { A, B, style: "blend", clash, tRide, tExit, tIn: tExit, tSwap: k(8), end: k(16) };
    }
    if (s.style === "fade") {
      // A crossfade with no beat-matching. B comes up under A over 6 bars while A
      // fades under a closing filter, and A's singer leaves before B's arrives.
      const a = n => tExit + n * bar(s.t);
      const B = startDeck(Bs, clipB, a(0), Bs.entry, 0);
      for (const st of ["drums", "bass", "other"]) { fade(B, st, a(0), a(6), 1); fade(A, st, a(2), a(8), 0); }
      fade(A, "vocals", a(0), a(4), 0); fade(B, "vocals", a(4), a(6), 1);
      A.filter.frequency.setValueAtTime(20000, a(2)); A.filter.frequency.exponentialRampToValueAtTime(2000, a(8));
      A.srcs.forEach(src => src.stop(a(8) + 0.1));
      return { A, B, style: "fade", tRide: tExit - 4 * bar(s.t), tExit, tIn: a(4), end: a(8) };
    }
    // Reset (echo-out): A's beat drops out on the downbeat (two tempos never
    // play together) and its melody and vocals carry two beats alone while a
    // filter closes. B drops in on its downbeat as A's last notes echo away.
    // With a beat bridge, B's own drums carry the tempo from A's to B's over 4 bars
    // (or, with no drum bar to chop, it's a plain echo-out after all). They start once
    // A's melody and vocals are gone, so A's tempo is left only in the echo.
    const a = n => tExit + n * bar(s.t);
    const br = drums && playBridge(a(0.75), Bs.t, drums);
    const bridge = !!br, tIn = br ? br.tIn : a(0.5);
    fade(A, "drums", a(0), a(0.25), 0); fade(A, "bass", a(0), a(0.25), 0);
    fade(A, "other", a(0.5), a(0.75), 0); fade(A, "vocals", a(0.5), a(0.75), 0);
    A.filter.frequency.setValueAtTime(20000, a(0));
    A.filter.frequency.exponentialRampToValueAtTime(3000, a(0.5));
    const echo = ctx.createDelay(2), feedback = ctx.createGain(), tone = ctx.createBiquadFilter(),
      thin = ctx.createBiquadFilter(), send = ctx.createGain(), out = ctx.createGain();
    echo.delayTime.value = 0.75 * 60 / s.t.analysis.bpm;  // dotted-eighth echo, on A's beat
    feedback.gain.value = 0.6; tone.type = "lowpass"; tone.frequency.value = 2500;
    thin.type = "highpass"; thin.frequency.value = 300; out.gain.value = 0.7; // keep the tail off B's low end
    send.gain.setValueAtTime(0, ctx.currentTime);
    send.gain.setValueAtTime(0, a(0)); send.gain.linearRampToValueAtTime(0.9, a(0.5));
    A.filter.connect(send).connect(echo).connect(tone).connect(feedback).connect(echo);
    tone.connect(thin).connect(out).connect(master);
    const stopEcho = () => {
      for (const node of [send, echo, tone, feedback, thin, out]) node.disconnect();
      echoes.delete(stopEcho);
    };
    echoes.add(stopEcho);
    at(a(8), stopEcho);
    A.srcs.forEach(src => src.stop(a(1)));
    // After a bridge the song drops in on the bars its drums came from, past any drumless
    // intro, unless that leaves it under 8 bars before its planned exit.
    const B = startDeck(Bs, clipB, tIn, br && (Bs.exit ?? Bs.end) - drums.start >= 8 * bar(Bs.t) ? drums.start : Bs.entry, 1);
    return { A, B, style: "reset", bridge, stopBridge: br?.stop, tRide: tExit - 4 * bar(s.t), tExit, tIn, end: Math.max(a(1), tIn) + 0.1 };
  }

  const bpmAt = (d, now) => d.t.analysis.bpm * rateAt(d.s, posAt(d, now));

  function stageText(m, now) {
    const A = name(m.A.t), B = name(m.B.t), target = (m.A.t.analysis.bpm * m.A.s.rout).toFixed(1);
    if (m.style === "fade") {
      const why = [m.A.t, m.B.t].map(t => t.analysis.groove_note && `${name(t)} has ${t.analysis.groove_note}`).filter(Boolean).join(", ");
      return now < m.tExit ? `Crossfade coming (${why}, so no beat-matching).` : `Crossfade: ${A} fading out, ${B} coming up.`;
    }
    const bpms = `${m.A.t.analysis.bpm.toFixed(0)} → ${m.B.t.analysis.bpm.toFixed(0)} BPM`;
    if (m.bridge) return now < m.tExit
      ? `Beat bridge coming: ${bpms} is too big a jump to blend, so ${A} echoes out and ${B}'s own drums build for 4 bars before it drops in.`
      : now < m.tIn ? `Beat bridge: ${B}'s drums building at ${m.B.t.analysis.bpm.toFixed(0)} BPM. It drops in after the snare roll.` : `${B} dropped in at its own tempo.`;
    if (m.style === "reset") return now < m.tExit
      ? `Echo-out coming: ${m.A.t.analysis.bpm.toFixed(0)} → ${m.B.t.analysis.bpm.toFixed(0)} BPM is too big a jump to blend, so ${A} will drop its beat for two beats and echo out as ${B} drops in.`
      : `Echo-out: ${A} echoing away, ${B} dropping in at its own tempo.`;
    if (now < m.tExit) return `Tempo ride: ${A} easing toward ${target} BPM (now ${bpmAt(m.A, now).toFixed(1)}), key locked. ${B} will start at the same tempo.`;
    const bars = m.A.s.blendBars, bar1 = Math.floor((now - m.tExit) / (240 / m.A.s.meet));
    const n = Math.floor(bar1 * 16 / bars); // stage on the 16-bar scale
    const what = m.dj ? (n < 4 ? (m.clash ? `${B} waits: the keys clash, so its hats come in just before the swap.` : `${B}'s hats and percussion creeping in under ${A}'s groove.`)
      : n < 8 ? `${m.clash ? `${B}'s melody waits (the keys clash)` : `${B}'s melody in`}, ${A}'s vocals leaving at the end of a line. Bass swap at bar ${bars / 2 + 1}.`
      : n < 12 ? (m.clash ? `Swapped on the downbeat: ${B}'s kick, bass, melody and vocals have taken over. ${A}'s hats fading.` : `Bass swapped: ${B}'s kick and bass have taken over. ${A}'s hats and melody fading.`)
      : `${B}'s vocals in.`)
      : n < 4 ? (m.clash ? `${B}'s melody waits until ${A}'s is gone (the keys clash).` : `${B}'s melody creeping in over ${A}'s beat.`)
      : n < 8 ? `Vocal handoff: ${A}'s vocals fading out. Groove swap at bar ${bars / 2 + 1}.`
      : n < 12 ? (m.clash ? `Swapped on the downbeat: ${B} has taken over.` : `Groove swapped: ${B}'s drums and bass have taken over. ${A}'s melody fading.`)
      : `${B}'s vocals in.`;
    return `Bar ${bar1 + 1} of ${bars}. ${what}`;
  }

  // ---------- driver ----------
  const EARLY_LEAD = 90;  // a cold render on the cloud takes ~50 s, so this keeps a margin
  let nextTrouble = "";  // why the next song isn't lined up, shown in place of "preparing next song…"
  // `quick` (Play): start from the song's original file, one small download, while its parts or
  // render load; they swap in at the same spot well before the first mix. Skip doesn't: it lands
  // 10 s before a mix, which needs the render right away.
  async function startMix(idx, pos, quick = false) {
    stopMix();
    running = true; currentIdx = idx; nextTrouble = "";
    const id = ++startId; // a newer start (Skip while loading) supersedes this one
    const s = plan[idx], from = Math.max(s.entry, pos ?? s.entry);
    const failed = e => {
      if (!running || id !== startId) return;
      stopMix(); $("mixNow").textContent = `Couldn't prepare ${name(s.t)} (${e.message}). Press Play to try again.`;
    };
    // Up to its first tempo change a render is the original stems, copied, so a song
    // that starts at its own speed plays them at once and the render takes over when
    // it arrives. Only with EARLY_LEAD seconds to spare, so a slow render still beats the change.
    const moves = s.curve.findIndex(k => k[1] !== 1), early = moves > 0 && s.curve[moves - 1][0] - from >= EARLY_LEAD;
    const fast = quick && (moves < 0 || early);  // at its own speed for long enough to swap the parts in
    $("mixNow").textContent = fast || early ? "Loading…" : "Preparing key-locked stems… (first time takes up to a minute per song)";
    // The small original goes first on its own: the 70 MB of parts would otherwise share the line with it.
    // Renders are asked for at once, though: the cloud takes up to a minute to make one, and asking downloads nothing.
    for (const p of [s, plan[idx + 1]]) if (p && rides(p)) requestRender(p).catch(() => {});
    let clip;
    try { clip = await (fast ? fileClip(s.t) : early ? originalClip(s.t) : loadClip(s)); } catch (e) { return failed(e); }
    loadClip(s).catch(() => {});  // the parts or render, for the swap below (swapClip reports a failure)
    if (plan[idx + 1]) loadClip(plan[idx + 1]).catch(() => {});
    if (!running || id !== startId) return;
    const d = current = startDeck(s, clip, ctx.currentTime + 0.1, from, 1);
    decks = [current];
    $("mixSkip").disabled = $("mixStop").disabled = $("mixPause").disabled = false;
    if (isLast(idx)) endOfSet(current);
    // Transitions are timed from the deck's map, so the next one waits for the render.
    if (fast || early) try { await swapClip(d, s); } catch (e) {
      if (!running || id !== startId || current !== d) return;
      if (!fast) return failed(e);
      // The song is already playing from its original: let it play out, and the next one starts after it.
      cache.delete(clipKey(s));
      return endOfSet(d);
    }
    if (running && current === d) { scheduleNext(); showSetlist(); }
  }

  // Play pressed before any song in the set is ready: the first one plays from its original file
  // while it's still being prepared, and once it's ready its parts take over at the same spot
  // (showSetlist -> replanLive -> swapClip). Measured on 2026-10-31: a new song's original is here
  // ~14 s after Add, but the song is ready only at ~108 s, long before its first mix.
  async function decodeOriginal(t) {
    try { return await ctx.decodeAudioData(await (await fetch(t.url)).arrayBuffer()); }
    catch { return ctx.decodeAudioData(await (await fetch(`/api/tracks/${t.id}/listen`)).arrayBuffer()); }  // e.g. an iPhone and .opus
  }
  // The whole original plays where the drums go; the other parts stay silent until the real ones swap in.
  async function fileClip(t) {
    const buf = await decodeOriginal(t), silent = ctx.createBuffer(1, 1, ctx.sampleRate), map = [[0, 0], [buf.duration, buf.duration]];
    return { bufs: { drums: buf, bass: silent, other: silent, vocals: silent }, map, inv: map };
  }
  async function warmStart(t, pos, played = []) {
    stopMix();
    running = true; currentIdx = played.length; nextTrouble = "";
    const id = ++startId;
    $("mixNow").textContent = "Loading…";
    let clip;
    try { clip = await fileClip(t); } catch (e) {
      if (running && id === startId) { stopMix(); $("mixNow").textContent = `Couldn't load ${name(t)} (${e.message}). Press Play to try again.`; }
      return;
    }
    if (!running || id !== startId) return;
    if (plannable(t)) plan = [...played, ...makePlan([t])];
    else {
      // Not analysed yet (Play with nothing else ready): it plays whole at its own speed, standing in with
      // only its length, until its analysis lands and the set is planned around it (showSetlist).
      const dur = clip.map[1][0];
      t = { ...t, analysis: { duration: dur } };
      plan = [...played, { t, entry: 0, rin: 1, rout: 1, inEnd: 0, settleEnd: 0, end: dur, curve: [[0, 1], [dur, 1]] }];
    }
    warming = t.id;
    const s = plan[currentIdx];
    current = startDeck(s, clip, ctx.currentTime + 0.1, Math.max(s.entry, pos ?? s.entry), 1);
    decks = [current];
    $("mixSkip").disabled = $("mixStop").disabled = $("mixPause").disabled = false;
    endOfSet(current);  // if it's still not ready at its end, the set moves on from there
    showSetlist();
  }

  async function scheduleNext() {
    const A = current, Bs = plan[currentIdx + 1];
    next = null;
    if (isLast(currentIdx)) return;
    let clip, drums;
    try {
      clip = await loadClip(Bs);
      drums = A.s.style === "reset" && bigJumpStyle(A.t, Bs.t) === "bridge" ? await loadBridge(Bs, clip) : null;
      if (drums) await loadHits(Bs.t); // the bridge's kit layer plays the song's own hits
    } catch (e) {
      if (!running || A !== current) return;
      // This song plays on; the next one is asked for again and starts when this one ends.
      cache.delete(clipKey(Bs));
      nextTrouble = ` · couldn't prepare ${name(Bs.t)} (${e.message}), trying again for when this song ends`;
      return endOfSet(A);
    }
    if (!running || A !== current) return;
    if (plan[currentIdx + 1] !== Bs) return scheduleNext(); // the set was replanned meanwhile
    if (ctx.currentTime >= timeAt(A, A.s.exit)) return endOfSet(A);
    if (plan[currentIdx + 2]) loadClip(plan[currentIdx + 2]).catch(() => {}); // start rendering the one after
    next = planMix(A, Bs, clip, drums);
    decks.push(next.B);
    at(next.end + 0.1, () => {
      if (!running || next?.A !== A) return;
      cache.delete(clipKey(A.s));
      current = next.B; currentIdx++; decks = [current];
      if (isLast(currentIdx)) endOfSet(current);
      scheduleNext();
    });
  }

  // A song has nothing to mix into if it's the last one, or if it was too far gone
  // to mix out of when a song was added. That song then starts once it ends.
  const isLast = i => !plan[i + 1] || plan[i].late;
  function endOfSet(d) {
    const end = timeAt(d, d.s.end);
    // Stems stop at 4:30, so a long song fades out instead of cutting.
    if (d.t.analysis.duration > d.t.stem_seconds) STEMS.forEach(st => fade(d, st, end - 8 * bar(d.t), end, 0));
    cancel(lateTimer);
    if (plan[currentIdx + 1]) loadClip(plan[currentIdx + 1]).catch(() => {});
    lateTimer = at(end, () => {
      if (!running || current !== d) return;
      if (plan[currentIdx + 1]) return startMix(currentIdx + 1);
      if (warming) {
        const played = [...new Set([...completed, ...plan.slice(0, currentIdx + 1).map(s => s.t.id)])];
        const rest = ticked().filter(t => ready(t) && !played.includes(t.id));
        const order = planOrder(rest, $("shape").value).order;
        if (order.length) return window.mixResume([...played, ...order.map(t => t.id)], order[0].id);
      }
      stopMix();
      window.clearMixResume?.();
      $("mixNow").textContent = "Set finished.";
      $("mixStep").textContent = "";
      $("meters").hidden = true;
      showSetlist();
    });
  }

  // Undo a deck's scheduled fades from `at` on (a last song that now has a next).
  function cancelFades(d, at) {
    for (const st of STEMS) {
      const v = levelAt(d, st, at), g = d.gains[st].gain;
      g.cancelScheduledValues(at); g.setValueAtTime(v, at);
      d.keys[st] = [...d.keys[st].filter(k => k[0] < at), [at, v]];
    }
  }

  // Give a playing (or lined-up) deck a new render of its song, after the song
  // following it changed. Renders agree up to the new tempo ride, so the cut is clean.
  async function swapClip(d, s) {
    const clip = await loadClip(s);
    if (!running || !decks.includes(d)) return;
    const at = Math.max(ctx.currentTime + 0.2, d.when), pos = posAt(d, at), off = interp(clip.inv, pos);
    Object.assign(d, { s, t: s.t, clip, bufOffset: off - (at - d.when) });
    if (s.t.analysis.lufs != null) {
      d.trim.gain.setValueAtTime(d.trim.gain.value, at);
      d.trim.gain.linearRampToValueAtTime(10 ** (boostDb(s.t) / 20), at + 0.1);
    }
    d.srcs = d.srcs.map((old, i) => {
      const src = ctx.createBufferSource(); src.buffer = clip.bufs[STEMS[i]];
      src.connect(d.gains[STEMS[i]]); src.start(at, off);
      retiring.add(old);
      old.onended = () => retiring.delete(old);
      try { old.stop(at); } catch {}
      return src;
    });
  }

  // Songs ticked, unticked, added or made ready mid-set. `order` starts with the songs
  // already played, the one playing and the one lined up, as planned.
  // `lead`: seconds from now before the playing song's next tempo change may start.
  function replanLive(order, lead = 30) {
    if (order.map(t => t.id + t.status).join() === plan.map(s => s.t.id + s.t.status).join()) return;
    const wasLast = isLast(currentIdx), cur = current, B = next?.B;
    plan = makePlan(order, wasLast ? { prev: plan, keep: currentIdx, from: posAt(cur, ctx.currentTime) + lead } : { prev: plan, keep: currentIdx + 1 });
    if (wasLast) {
      // The playing song now mixes out instead of ending the set.
      cancel(lateTimer);
      if (plan[currentIdx].late) return endOfSet(cur);
      cancelFades(cur, ctx.currentTime + 0.1);
      swapClip(cur, plan[currentIdx]).then(() => {
        if (!running || current !== cur) return;
        isLast(currentIdx) ? endOfSet(cur) : scheduleNext();  // a warm song that got ready with nothing after it
      }).catch(() => running && current === cur && endOfSet(cur));  // its parts didn't load: it plays out, then the next song starts
      return;
    }
    if (!B) return;
    if (clipKey(B.s) === clipKey(plan[currentIdx + 1])) B.s = plan[currentIdx + 1];
    else swapClip(B, plan[currentIdx + 1]);
  }

  function stopMix() {
    running = false;
    warming = null;
    timers = [];
    for (const stopEcho of echoes) stopEcho();
    decks.forEach(d => d.srcs.forEach(s => { try { s.stop(); } catch {} }));
    retiring.forEach(s => { try { s.stop(); } catch {} });
    retiring.clear();
    window.stopBeats?.();
    next?.stopBridge?.();
    decks = []; current = next = null;
    setPaused(false);
    $("mixSkip").disabled = $("mixStop").disabled = $("mixPause").disabled = true;
  }

  // ---------- set order ----------
  for (const [k, label] of Object.entries(SHAPES)) $("shape").add(new Option(label, k));
  try { $("shape").value = localStorage.getItem("shape") || "build"; } catch {}
  $("shape").onchange = () => { try { localStorage.setItem("shape", $("shape").value); } catch {} showSetlist(); };
  // Read when each transition is set up, so a change applies from the next one not yet lined up.
  try { $("transition").value = localStorage.getItem("transition") || "dj"; } catch {}
  $("transition").onchange = () => { try { localStorage.setItem("transition", $("transition").value); } catch {} };
  try { $("bigJump").value = localStorage.getItem("bigJump") || "auto"; } catch {}
  $("bigJump").onchange = () => { try { localStorage.setItem("bigJump", $("bigJump").value); } catch {} showSetlist(); };
  // How a jump too big to blend is crossed. Auto bridges between two steady grooves
  // into any genre with a kit (hip-hop and R&B bridges bring their 808 from the
  // bass stem); otherwise it echoes out. The bridge plays at the next song's own
  // tempo, so the size of the jump doesn't matter. A song with no drums of its own
  // (a piano ballad's drum stem is near silence) has nothing to bridge with.
  window.bigJumpStyle = (a, b) => {
    const choice = $("bigJump").value;
    if (choice !== "auto") return choice;
    const steady = a.analysis.groove !== false && b.analysis.groove !== false;
    return steady && genreOf(b) !== "other" && (b.analysis.drums_db ?? 0) > -40 ? "bridge" : "echo";
  };

  // Every plannable song is placed in the set, but only ready ones can play, so a
  // running mix skips the rest until they're ready.
  // During a jam (index.html), the set is the jam's songs instead of your ticks.
  const ticked = () => window.jamSongs?.filter(plannable) ?? tracks.filter(t => plannable(t) && seen.has(t.id) && !excluded.has(t.id));
  const ready = t => t.status === "ready";
  let setlist = { order: [], steps: [] }, setlistKey = "", stemOrder = "", aheadTimer = null;

  // Once the set stops changing, render its first songs on the helper, so Play finds
  // them done. Only the helper keeps them (in the bucket); nothing downloads yet.
  function renderAhead() {
    clearTimeout(aheadTimer);
    aheadTimer = setTimeout(() => {
      if (running) return;
      for (const s of makePlan(setlist.order.filter(ready)).slice(0, 3))
        if (rides(s)) requestRender(s).catch(() => {});  // Play asks again if this one failed
    }, 4000);
  }

  // Recompute the planned order when the ticked songs, their genres or status, or the
  // shape change; during a mix, replan what's still to come and mark where the mix is.
  window.showSetlist = () => {
    if (running && !current) return;
    const songs = ticked(), shape = $("shape").value;
    const key = shape + songs.map(t => t.id + genreOf(t) + t.status).join() + running + currentIdx + $("bigJump").value + $("beatsOn").checked;
    if (key === setlistKey) return;
    setlistKey = key;
    const fixedTo = isLast(currentIdx) ? currentIdx : currentIdx + 1;
    if (running && plan.length) {
      // The songs played, playing and lined up stay; the rest is planned to follow them.
      // The latest copy of each song, so one that got ready since it was planned counts as ready.
      const fixed = plan.slice(0, fixedTo + 1).map(s => songs.find(t => t.id === s.t.id) ?? s.t), ids = new Set(fixed.map(t => t.id));
      if (fixed.some(t => !plannable(t))) return;  // playing before its analysis lands: nothing to plan around yet
      const rest = songs.filter(t => !ids.has(t.id) && !completed.has(t.id)), tail = fixed[fixed.length - 1];
      const order = [...fixed, ...(rest.length ? planOrder([tail, ...rest], shape, tail).order.slice(1) : [])];
      const warm = warming && fixed.find(t => t.id === warming);
      if (!warm) replanLive(order.filter(ready));
      else if (ready(warm)) { warming = null; replanLive(order.filter(ready), EARLY_LEAD); }  // its parts swap in now
      // else: still preparing, so the plan holds; nothing can mix out of it yet
      setlist = { order, ...planOrder.describe(order, shape) };
    } else setlist = planOrder(songs, shape);
    // The GPU splits the songs still waiting in the order they'll play.
    const waiting = JSON.stringify({ ids: setlist.order.filter(t => !ready(t)).map(t => t.id) });
    if (waiting !== stemOrder) {
      stemOrder = waiting;
      fetch("/api/stem-order", { method: "POST", headers: { "Content-Type": "application/json" }, body: waiting });
    }
    if (!running) renderAhead();
    // The lined-up transition is already scheduled, so label it as it will play, not by the menu.
    const stepNote = i => i === currentIdx && next?.style === "reset"
      ? setlist.steps[i].note.replace(/beat bridge|echo-out/, next.bridge ? "beat bridge" : "echo-out") : setlist.steps[i].note;
    const where = i => !running ? "" : i < currentIdx ? "played · " : i === currentIdx ? "▶ playing · " : i === fixedTo ? "up next (lined up) · " : "";
    $("setlist").innerHTML = setlist.order.map((t, i) =>
      `<li data-id="${t.id}"${running && i < currentIdx ? ' class=muted' : ""}><b>${esc(name(t))}</b> <span class=muted>${where(i)}${ready(t) ? "" : `preparing · ${t.status} · `}${t.analysis.bpm.toFixed(0)} BPM · ${t.analysis.camelot} · ${genreOf(t)} · energy ${Math.round(setlist.energy.get(t.id) * 100)}${running && i >= currentIdx && !window.jamSongs && excluded.has(t.id) ? " · unticked, but already playing or lined up" : ""}${$("beatsOn").checked && (!layerFits(t) || drumsEnough(t)) ? ` · no beat layer (${drumsEnough(t) ? "its own drums are enough" : "already very loud"})` : ""}</span>` +
      (setlist.steps[i] ? `<br><span class="muted ${setlist.steps[i].blend ? "" : "err"}">↓ ${stepNote(i)}</span>` : "") + "</li>").join("");
  };

  function play() {
    ctx.resume();
    stopMix();
    completed.clear();
    showSetlist();
    if (!setlist.order.length) {
      // Nothing analysed to play: the newest song you added plays straight from its download, about 14 s
      // before its analysis would have let it, and joins tonight's set.
      const fresh = !window.jamSongs && [...tracks].reverse().find(t => t.status !== "error" && !plannable(t) && t.url);
      if (fresh) { seen.add(fresh.id); excluded.delete(fresh.id); return warmStart(fresh); }
      $("mixNow").textContent = window.jamSongs ? "No jam song is analysed yet." : "Tick at least one song first.";
      return;
    }
    const order = setlist.order.filter(ready);
    cache.clear();
    if (!order.length) return warmStart(setlist.order[0]);
    plan = makePlan(order);
    startMix(0, undefined, true);
  }
  $("mixPlay").onclick = play;
  // Play one song you asked for (Play when ready, or Play on "is ready"): from its download if it isn't
  // analysed yet, then the set planned to start from it. False if it can't play yet.
  window.mixPlaySong = id => {
    const t = tracks.find(x => x.id === id);
    if (!t || t.status === "error" || !t.url) return false;
    ctx.resume();
    stopMix();
    completed.clear();
    seen.add(t.id); excluded.delete(t.id);  // it joins tonight's set
    showSetlist();
    cache.clear();
    if (!ready(t)) { warmStart(t); return true; }
    const others = setlist.order.filter(x => x.id !== t.id);
    plan = makePlan(planOrder([t, ...others], $("shape").value, t).order.filter(ready));
    startMix(0, undefined, true);
    return true;
  };
  // Pick up a set after a reload (index.html saves where it was): the saved order, from song `id` at `pos`.
  // The songs before it stay in the plan as played, so they don't come round again. A song that's gone, or
  // a spot already inside its mix, carries on from the start of the next song still here.
  window.mixResume = (ids, id, pos) => {
    ctx.resume();
    stopMix();
    showSetlist();
    const here = new Map(setlist.order.filter(t => ready(t) || t.id === id).map(t => [t.id, t]));
    const fresh = !window.jamSongs && tracks.find(t => t.id === id && t.status !== "error" && t.url);
    if (fresh) { here.set(id, fresh); seen.add(id); excluded.delete(id); }
    const order = ids.map(i => here.get(i)).filter(Boolean);
    let idx = order.findIndex(t => t.id === id);
    if (idx < 0) { pos = undefined; idx = order.findIndex(t => ids.indexOf(t.id) > ids.indexOf(id)); }
    if (idx < 0) return false;
    completed.clear();
    ids.slice(0, ids.indexOf(order[idx].id)).forEach(i => completed.add(i));
    const played = order.slice(0, idx).map(t => ({ t, entry: 0, rin: 1, rout: 1, curve: [[0, 1]] }));
    cache.clear();
    if (!ready(order[idx])) { warmStart(order[idx], pos, played); return true; }
    plan = [...played, ...makePlan(order.slice(idx))];  // it comes in at its own speed, as a set's first song does
    const s = plan[idx];
    if (pos != null && !isLast(idx) && pos > (s.style === "blend" ? s.rideStart : s.exit) - 10) {
      if (!plan[idx + 1]) return false;
      idx++; pos = undefined;
    }
    startMix(idx, pos, true);
    return true;
  };
  // Pause freezes the whole mix where it is, mid-song or mid-transition. It stops
  // the audio clock, which stops every scheduled fade, swap and beat with it.
  function setPaused(on) {
    paused = on;
    on ? ctx.suspend() : ctx.resume();
    $("mixPause").textContent = on ? "▶ Resume" : "⏸ Pause";
  }
  $("mixPause").onclick = () => running && setPaused(!paused);
  document.addEventListener("keydown", e => {
    if (e.code !== "Space" || !running || /INPUT|SELECT|TEXTAREA|BUTTON/.test(e.target.tagName)) return;
    e.preventDefault(); setPaused(!paused);
  });
  $("mixStop").onclick = () => { stopMix(); window.clearMixResume?.(); $("mixNow").textContent = "Stopped."; $("mixStep").textContent = ""; $("meters").hidden = true; };
  // Jump to 10 seconds before the next tempo ride (or the one after, if already in it).
  $("mixSkip").onclick = () => {
    let idx = currentIdx;
    if (next && ctx.currentTime > next.tRide - 12) idx++;
    if (isLast(idx)) return;
    const s = plan[idx];
    startMix(idx, (s.style === "blend" ? s.rideStart : s.exit - 4 * bar(s.t)) - 10); // only blends have a ride
  };

  // For checking beat alignment from the browser console.
  window.mixDebug = () => ({ plan, ids: [...new Set([...completed, ...plan.map(s => s.t.id)])], next, current, posAt, timeAt });
  // For the beat layer (beats.js).
  window.mixState = () => ({ running, paused, current, currentIdx, next, posAt, timeAt, warming: !!warming });
  // For the app page, which draws the set from it.
  window.mixSetlist = () => setlist;
  window.mixMaster = master;
  window.mixOutput = ceiling; // the very end of the chain, for level checks

  setInterval(() => {
    if (!running || !current) return;
    const now = ctx.currentTime, cur = current, pos = posAt(cur, now);
    let line = `Playing: ${name(cur.t)}${cur.t.analysis.bpm ? ` (${bpmAt(cur, now).toFixed(1)} BPM)` : ""} at ${fmt(pos)}`;
    if ($("beatsOn").checked && (!layerFits(cur.t) || drumsEnough(cur.t))) line += ` · beat layer resting (${drumsEnough(cur.t) ? "its own drums are enough" : "this song is already very loud"})`;
    if (next) {
      line += now < next.tRide
        ? ` · Next: ${name(next.B.t)} (${next.B.t.analysis.bpm} BPM), ${next.bridge ? "beat bridge" : { blend: "tempo ride", reset: "echo-out", fade: "crossfade" }[next.style]} starts in ${fmt(next.tRide - now)}`
        : ` → ${name(next.B.t)}`;
      $("mixStep").textContent = now >= next.tRide ? stageText(next, now) : "";
    } else {
      line += plan[currentIdx + 1] ? nextTrouble || " · preparing next song…" : " · last song";
      $("mixStep").textContent = "";
    }
    if (pos < cur.s.settleEnd && cur.s.rin !== 1 && (!next || now < next.tRide))
      $("mixStep").textContent = `Settling: ${name(cur.t)} drifting back to its own ${cur.t.analysis.bpm} BPM.`;
    $("mixNow").textContent = (paused ? "Paused · " : "") + line;
    for (const li of $("setlist").children) li.style.background = li.dataset.id === cur.t.id ? "#ffd" : "";

    const body = $("meters").querySelector("tbody");
    $("meters").hidden = false;
    body.innerHTML = decks.filter(d => d.when <= now + 0.05).map((d, i) =>
      `<tr class="${i ? "b" : ""}"><td>${esc(name(d.t))}</td>` +
      STEMS.map(st => `<td><div class="meter"><div style="width:${Math.round(levelAt(d, st, now) * 100)}%"></div></div></td>`).join("") +
      "</tr>").join("");
  }, 100);
})();
