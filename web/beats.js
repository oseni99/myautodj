// Beat layer: extra percussion played on top of the mix, locked to the
// playing song's beat grid (including through tempo rides and blends).
// All sounds are synthesized, so there are no samples to license.
// Uses ctx, genreOf and the mixState()/mixMaster hooks from mix.js.
(() => {
  const LOOKAHEAD = 0.15; // seconds of notes scheduled ahead of the clock
  const $ = id => document.getElementById(id);

  // ---------- sounds ----------
  const noise = (() => {
    const b = ctx.createBuffer(1, ctx.sampleRate, ctx.sampleRate), d = b.getChannelData(0);
    for (let i = 0; i < d.length; i++) d[i] = Math.random() * 2 - 1;
    return b;
  })();
  const bus = ctx.createGain();
  bus.connect(window.mixMaster);
  // A beat bridge has its own output, so it plays even with the beat layer off.
  // A fast limiter clamps the drum hits, so the bridge sits at a full level without
  // clipping (drums alone are all peaks), then +6 dB to sit level with the songs.
  const bridgeBus = ctx.createDynamicsCompressor();
  bridgeBus.threshold.value = -14; bridgeBus.knee.value = 0;
  bridgeBus.ratio.value = 20; bridgeBus.attack.value = 0; bridgeBus.release.value = 0.08;
  const bridgeOut = ctx.createGain(); bridgeOut.gain.value = 2;
  bridgeBus.connect(bridgeOut).connect(window.mixMaster);
  let out = bus; // where new sounds go
  const sources = new Set();
  function track(source) {
    sources.add(source);
    source.onended = () => sources.delete(source);
    return source;
  }
  window.stopBeats = () => {
    for (const source of sources) { try { source.stop(); } catch {} }
    sources.clear();
    scheduledTo = ctx.currentTime;
    lastDeck = null;
  };

  // A gain envelope: quick attack, exponential decay. Returns the gain node.
  function env(t, v, decay, attack = 0.002) {
    const g = ctx.createGain();
    g.gain.setValueAtTime(0.0001, t);
    g.gain.exponentialRampToValueAtTime(Math.max(v, 0.0002), t + attack);
    g.gain.exponentialRampToValueAtTime(0.0001, t + attack + decay);
    g.connect(out);
    return g;
  }
  function osc(type, t, f0, f1, glide, dur, out) {
    const o = track(ctx.createOscillator()); o.type = type;
    o.frequency.setValueAtTime(f0, t);
    if (f1 !== f0) o.frequency.exponentialRampToValueAtTime(f1, t + glide);
    o.connect(out); o.start(t); o.stop(t + dur);
  }
  function hiss(t, dur, out, filterType, freq, q = 1) {
    const s = track(ctx.createBufferSource()); s.buffer = noise; s.loop = true;
    const f = ctx.createBiquadFilter(); f.type = filterType; f.frequency.value = freq; f.Q.value = q;
    s.connect(f).connect(out); s.start(t, Math.random() * 0.5); s.stop(t + dur);
    return f;
  }

  const SOUNDS = {
    kick: (t, v) => osc("sine", t, 120, 45, 0.08, 0.3, env(t, v, 0.25)),
    shaker: (t, v) => hiss(t, 0.08, env(t, v * 0.35, 0.05, 0.006), "bandpass", 7000, 0.8),
    rim: (t, v) => { const e = env(t, v * 0.45, 0.035); osc("triangle", t, 1750, 1750, 0, 0.05, e); hiss(t, 0.03, e, "bandpass", 3000, 2); },
    clave: (t, v) => osc("sine", t, 2500, 2500, 0, 0.06, env(t, v * 0.4, 0.045)),
    congaHi: (t, v) => osc("sine", t, 390, 260, 0.02, 0.25, env(t, v * 0.55, 0.18)),
    congaLo: (t, v) => osc("sine", t, 270, 180, 0.02, 0.3, env(t, v * 0.6, 0.22)),
    hat: (t, v) => hiss(t, 0.05, env(t, v * 0.3, 0.03, 0.002), "highpass", 9000, 0.7),
    openHat: (t, v) => hiss(t, 0.3, env(t, v * 0.25, 0.22, 0.002), "highpass", 8000, 0.7),
    snap: (t, v) => hiss(t, 0.03, env(t, v * 0.55, 0.02, 0.001), "bandpass", 2600, 3),
    tamb: (t, v) => { hiss(t, 0.12, env(t, v * 0.3, 0.09, 0.003), "bandpass", 9000, 1.5); osc("sine", t, 6500, 6500, 0, 0.06, env(t, v * 0.06, 0.05)); },
    snare: (t, v) => { hiss(t, 0.15, env(t, v * 0.5, 0.12), "bandpass", 1800, 0.8); osc("triangle", t, 220, 160, 0.03, 0.1, env(t, v * 0.3, 0.08)); },
    // Drop impact: a deep pitch-falling boom with a burst of air.
    boom: (t, v) => { osc("sine", t, 70, 32, 0.6, 1.4, env(t, v, 1.2, 0.003)); hiss(t, 0.5, env(t, v * 0.35, 0.4), "lowpass", 3000); },
    clap: (t, v) => { for (const d of [0, 0.011, 0.023]) hiss(t + d, 0.05, env(t + d, v * 0.5, d === 0.023 ? 0.14 : 0.01), "bandpass", 1400, 1.2); },
    // Talking drum: a pitch bend up (squeeze) or down (release).
    talkUp: (t, v) => osc("triangle", t, 140, 230, 0.12, 0.3, env(t, v * 0.5, 0.25)),
    talkDown: (t, v) => osc("triangle", t, 230, 140, 0.12, 0.3, env(t, v * 0.5, 0.25)),
  };

  // Rising noise sweep from t0 to t1, then an impact on t1 (the groove swap).
  function riser(t0, t1, v, impact = true) {
    const g = ctx.createGain(); g.connect(out);
    g.gain.setValueAtTime(0.0001, t0); g.gain.exponentialRampToValueAtTime(0.35 * v, t1 - 0.02);
    g.gain.linearRampToValueAtTime(0, t1);
    const f = hiss(t0, t1 - t0, g, "bandpass", 400, 3);
    f.frequency.setValueAtTime(400, t0); f.frequency.exponentialRampToValueAtTime(7000, t1);
    if (!impact) return;
    SOUNDS.kick(t1, v);
    hiss(t1, 0.6, env(t1, 0.4 * v, 0.5), "lowpass", 5000);
  }

  // ---------- patterns ----------
  // 16 steps per bar; each part has a minimum intensity before it plays.
  // Velocity arrays list the steps that hit.
  const KITS = {
    afrobeats: {
      swing: 0.12, // fraction of a 16th the off-16ths are pushed late
      parts: [
        { sound: "shaker", min: 0, hits: { 0: .45, 1: .3, 2: .9, 3: .3, 4: .45, 5: .3, 6: .9, 7: .3, 8: .45, 9: .3, 10: .9, 11: .3, 12: .45, 13: .3, 14: .9, 15: .3 } },
        { sound: "rim", min: 35, hits: { 0: .8, 3: .7, 6: .7, 10: .8, 12: .6 } }, // the 3-3-2 Afrobeats bell
        { sound: "congaHi", min: 60, hits: { 2: .6, 3: .5, 10: .6 } },
        { sound: "congaLo", min: 60, hits: { 7: .7, 14: .7 } },
      ],
      // Talking-drum fill across the last two beats of every 8-bar phrase
      fill: { min: 80, hits: { 8: "talkUp", 10: "talkDown", 11: "talkUp", 12: "talkDown", 14: "talkUp" } },
    },
    amapiano: {
      swing: 0.2,
      parts: [
        { sound: "shaker", min: 0, hits: { 0: .4, 1: .25, 2: .8, 3: .3, 4: .4, 5: .25, 6: .8, 7: .3, 8: .4, 9: .25, 10: .8, 11: .3, 12: .4, 13: .25, 14: .8, 15: .3 } },
        { sound: "clap", min: 35, hits: { 4: .7, 12: .7 } },
        { sound: "rim", min: 35, hits: { 3: .4, 7: .4, 11: .4, 15: .3 } },
        // No log drum: amapiano songs have their own, and a second one clashed.
        { sound: "openHat", min: 60, hits: { 2: .4, 6: .4, 10: .4, 14: .4 } },
      ],
      fill: { min: 80, hits: { 8: "rim", 10: "rim", 12: "clap", 13: "rim", 14: "clap", 15: "rim" } },
    },
    hiphop: {
      swing: 0.08,
      parts: [
        { sound: "hat", min: 0, hits: { 0: .7, 2: .4, 4: .6, 6: .4, 8: .7, 10: .4, 12: .6, 14: .4 } },
        { sound: "clap", min: 35, hits: { 4: .5, 12: .6 } }, // backbeat on 2 and 4
        { sound: "hat", min: 60, hits: { 1: .25, 3: .3, 5: .25, 7: .3, 9: .25, 11: .3, 13: .35, 15: .45 } }, // trap 16th hats
        { sound: "openHat", min: 60, hits: { 6: .35 } },
        { sound: "rim", min: 60, hits: { 7: .35, 15: .3 } },
      ],
      // A hi-hat roll with two claps into the next phrase
      fill: { min: 80, hits: { 8: "hat", 9: "hat", 10: "hat", 11: "hat", 12: "clap", 13: "hat", 14: "clap", 15: "hat" } },
    },
    rnb: {
      swing: 0.15,
      parts: [
        { sound: "hat", min: 0, hits: { 0: .45, 2: .3, 4: .4, 6: .3, 8: .45, 10: .3, 12: .4, 14: .3 } },
        { sound: "snap", min: 35, hits: { 4: .6, 12: .6 } }, // finger snaps on 2 and 4
        { sound: "rim", min: 60, hits: { 11: .25 } },
      ],
      fill: { min: 80, hits: { 10: "rim", 13: "rim", 14: "snap" } },
    },
    dancehall: {
      swing: 0.05,
      parts: [
        { sound: "shaker", min: 0, hits: { 0: .45, 1: .3, 2: .6, 3: .4, 4: .45, 5: .3, 6: .6, 7: .4, 8: .45, 9: .3, 10: .6, 11: .4, 12: .45, 13: .3, 14: .6, 15: .4 } },
        { sound: "rim", min: 35, hits: { 0: .7, 3: .8, 6: .7, 10: .8, 12: .6 } }, // the 3-3-2 dembow figure
        { sound: "clap", min: 35, hits: { 4: .5, 12: .6 } },
        { sound: "congaLo", min: 60, hits: { 7: .6, 15: .5 } },
      ],
      fill: { min: 80, hits: { 8: "rim", 10: "rim", 11: "rim", 12: "clap", 14: "rim", 15: "clap" } },
    },
    house: {
      swing: 0,
      parts: [
        { sound: "openHat", min: 0, hits: { 2: .6, 6: .6, 10: .6, 14: .6 } }, // off-beat hats; the song brings the kick
        { sound: "clap", min: 35, hits: { 4: .6, 12: .6 } },
        { sound: "shaker", min: 60, hits: { 0: .35, 1: .2, 2: .5, 3: .2, 4: .35, 5: .2, 6: .5, 7: .2, 8: .35, 9: .2, 10: .5, 11: .2, 12: .35, 13: .2, 14: .5, 15: .2 } },
      ],
      // Clap build into the next phrase
      fill: { min: 80, hits: { 8: "clap", 10: "clap", 12: "clap", 13: "clap", 14: "clap", 15: "clap" } },
    },
    pop: {
      swing: 0,
      parts: [
        { sound: "tamb", min: 0, hits: { 0: .4, 2: .35, 4: .7, 6: .35, 8: .4, 10: .35, 12: .7, 14: .35 } },
        { sound: "clap", min: 35, hits: { 4: .6, 12: .6 } },
        { sound: "shaker", min: 60, hits: { 0: .35, 1: .2, 2: .5, 3: .2, 4: .35, 5: .2, 6: .5, 7: .2, 8: .35, 9: .2, 10: .5, 11: .2, 12: .35, 13: .2, 14: .5, 15: .2 } },
      ],
      fill: { min: 80, hits: { 12: "clap", 13: "clap", 14: "tamb", 15: "tamb" } },
    },
  };

  // ---------- settings ----------
  const settings = { on: false, kit: "auto", amount: 50 };
  try { Object.assign(settings, JSON.parse(localStorage.getItem("beatLayer") || "{}")); } catch {}
  const save = () => { try { localStorage.setItem("beatLayer", JSON.stringify(settings)); } catch {} };
  $("beatsOn").checked = settings.on; $("beatKit").value = settings.kit; $("beatAmt").value = settings.amount;
  $("beatsOn").onchange = e => { settings.on = e.target.checked; save(); };
  $("beatKit").onchange = e => { settings.kit = e.target.value; save(); };
  $("beatAmt").oninput = e => { settings.amount = +e.target.value; save(); };

  // ---------- scheduler ----------
  let scheduledTo = 0, lastDeck = null;
  const risers = new WeakSet();
  window.beatLog = []; // recent [clockTime, sound] pairs, for checking timing

  const kitFor = d => KITS[settings.kit === "auto" ? genreOf(d.t) : settings.kit];

  // Real hits from the song's own drum stem (analysis keeps one clean snare or clap,
  // and hat or shaker, per song) replace the noise-based sounds; pitched ones
  // (congas, talking drum) and songs without hits stay synthesized.
  const HIT = { clap: "mid", snare: "mid", snap: "mid", rim: "mid", clave: "mid", shaker: "high", hat: "high", openHat: "high", tamb: "high" };
  const HIT_LEVEL = { mid: 0.5, high: 0.35 };
  const hitCache = new Map(), hitLoads = new Map(); // track id -> { mid, high } buffers / their loading promise
  // Resolves once a song's hits are ready (mix.js awaits it before scheduling a bridge).
  window.loadHits = song => {
    if (!song.analysis.hits) return Promise.resolve(null);
    if (!hitLoads.has(song.id))
      hitLoads.set(song.id, Promise.all(Object.entries(song.analysis.hits).map(async ([k, url]) => [k, await ctx.decodeAudioData(await (await fetch(url)).arrayBuffer())]))
        .then(e => { hitCache.set(song.id, Object.fromEntries(e)); return hitCache.get(song.id); },
          () => { setTimeout(() => hitLoads.delete(song.id), 5000); return null; })); // failed (helper restarting?): retry in 5 s, not every tick
    return hitLoads.get(song.id);
  };
  function hitsFor(song) {
    loadHits(song);
    return hitCache.get(song.id);
  }
  function play(song, name, t, v) {
    const kind = HIT[name], buf = kind && hitsFor(song)?.[kind];
    if (!buf) return SOUNDS[name](t, v);
    const src = track(ctx.createBufferSource()), g = ctx.createGain(), len = name === "hat" ? 0.06 : buf.duration, lvl = v * HIT_LEVEL[kind];
    g.gain.setValueAtTime(lvl, t); g.gain.setValueAtTime(lvl, t + len - 0.01); g.gain.linearRampToValueAtTime(0, t + len);
    src.buffer = buf; src.connect(g).connect(out); src.start(t, 0, len);
  }

  // Song position of 16th step k, read from the stored beat grid (not rebuilt
  // from the rounded tempo, which drifts a few ms by the end of a song).
  function stepPos(beats, k) {
    const i = Math.min(Math.max(Math.floor(k / 4), 0), beats.length - 2);
    return beats[i] + (k - 4 * i) * (beats[i + 1] - beats[i]) / 4;
  }
  function firstStep(beats, pos) {
    let lo = 0, hi = beats.length - 1;
    while (hi - lo > 1) { const m = (lo + hi) >> 1; beats[m] <= pos ? lo = m : hi = m; }
    let k = 4 * lo;
    while (stepPos(beats, k) < pos) k++;
    return k;
  }

  // Schedule every 16th step of deck d's grid that falls in [from, to).
  function scheduleSteps(st, d, from, to) {
    const a = d.t.analysis, kit = kitFor(d), beats = a.beats;
    // No steady beat, no kit for this genre, already too loud, or its own drums are enough.
    if (a.groove === false || !kit || !layerFits(d.t) || drumsEnough(d.t) || d.t.status !== "ready") return;  // nor on a song still preparing
    const kDown = 4 * beats.findIndex(b => Math.abs(b - a.downbeats[0]) < 0.01);
    // Start a little early, because a swung note can land in this window from a step just before it.
    const p0 = st.posAt(d, from - 0.06), p1 = st.posAt(d, to);
    const level = settings.amount, vol = 0.35 + 0.65 * level / 100;
    for (let k = firstStep(beats, p0); stepPos(beats, k) < p1; k++) {
      const step = (((k - kDown) % 16) + 16) % 16, bar = Math.floor((k - kDown) / 16);
      let t = st.timeAt(d, stepPos(beats, k));
      if (step % 2) t += kit.swing * (st.timeAt(d, stepPos(beats, k + 1)) - t); // swing the off-16ths
      if (t < from || t >= to) continue;
      const fillBar = kit.fill && level >= kit.fill.min && ((bar % 8) + 8) % 8 === 7 && kit.fill.hits[step];
      for (const p of kit.parts) {
        if (level < p.min || p.hits[step] == null) continue;
        if (fillBar && p.sound !== "shaker") continue; // the fill takes over this bar's second half
        play(d.t, p.sound, t, p.hits[step] * vol);
        window.beatLog.push([t, p.sound]);
      }
      if (fillBar) { play(d.t, kit.fill.hits[step], t, 0.8 * vol); window.beatLog.push([t, kit.fill.hits[step]]); }
    }
    if (window.beatLog.length > 400) window.beatLog.splice(0, 200);
  }

  // ---------- beat bridge ----------
  // A 4-bar build between two songs too far apart in tempo to blend. The incoming
  // song's own drums play at its own tempo (`drums` is { buf, beats: buffer times of
  // its 17 beats, gain }), slightly dulled at first and fully open by bar 3. Its kit
  // joins in bar 3. Bar 4 is a snare roll speeding up into one beat of silence, and
  // the song drops in on a boom. Returns { tIn, stop }. Stop/Skip need stop() to
  // silence it, because it's scheduled minutes ahead.
  window.playBridge = (t0, song, drums) => {
    const kit = KITS[genreOf(song)] ?? KITS.afrobeats;
    const times = drums.beats.map(x => t0 + x - drums.beats[0]);
    const at16 = k => times[k >> 2] + (k % 4) / 4 * (times[(k >> 2) + 1] - times[k >> 2]);
    const g = ctx.createGain(); g.connect(bridgeBus);
    const tone = ctx.createBiquadFilter(); tone.type = "lowpass"; tone.connect(g);
    tone.frequency.setValueAtTime(4000, t0); tone.frequency.exponentialRampToValueAtTime(18000, times[8]);
    // Strong drums of its own: just those, up to one beat of silence before the drop. Otherwise the kit,
    // a snare roll and a riser build it up.
    const plain = drumsEnough(song), stopAt = times[plain ? 15 : 14];
    const src = track(ctx.createBufferSource()), e = ctx.createGain();
    src.buffer = drums.buf;
    e.gain.setValueAtTime(drums.gain, t0); e.gain.setValueAtTime(drums.gain, stopAt - 0.03); e.gain.linearRampToValueAtTime(0, stopAt);
    src.connect(e).connect(tone); src.start(t0, drums.beats[0], stopAt - t0 + 0.05);
    out = g;
    for (let k = 0; k < 64 && !plain; k++) {
      const t = at16(k), beat = k >> 2, step = k % 16;
      if (beat >= 8 && beat < 14)
        for (const p of kit.parts) if (p.min <= 35 && p.hits[step] != null) play(song, p.sound, t, p.hits[step] * 0.6);
      // Snare roll: 8ths on beat 13, 16ths on 14, 32nds on 15, then silence on 16.
      const roll = beat === 12 ? k % 2 === 0 : beat === 13 || beat === 14;
      if (roll) SOUNDS.snare(t, 0.3 + 0.6 * (k - 48) / 12);
      if (beat === 14) SOUNDS.snare(t + (at16(k + 1) - t) / 2, 0.3 + 0.6 * (k - 47.5) / 12);
    }
    if (!plain) riser(times[12], times[15], 0.8, false);
    SOUNDS.boom(times[16], 0.5);
    out = bus;
    return { tIn: times[16], stop: () => { try { src.stop(); } catch {} g.disconnect(); } };
  };

  setInterval(() => {
    const st = window.mixState(), now = ctx.currentTime;
    bus.gain.value = settings.on ? 0.7 : 0; // -3 dB: under the song, not pushing it into the clipper
    if (st.current) { hitsFor(st.current.t); if (st.next) hitsFor(st.next.B.t); } // load ahead of the first note
    if (!settings.on || !st.running || !st.current) { scheduledTo = now; lastDeck = null; return; }
    const lead = time => st.next && time >= st.next.tIn ? st.next.B : st.current;
    if (lead(now) !== lastDeck && lastDeck !== st.current) scheduledTo = now; // mix restarted or skipped
    lastDeck = lead(now);
    const from = Math.max(scheduledTo, now), to = now + LOOKAHEAD;
    // The next song's grid takes over on its first downbeat, so split the window there.
    const cut = st.next && from < st.next.tIn && st.next.tIn < to ? st.next.tIn : null;
    const stopA = st.next?.bridge ? st.next.tExit : Infinity; // a beat bridge plays its own drums in between
    if (cut) { scheduleSteps(st, st.current, from, Math.min(cut, stopA)); scheduleSteps(st, st.next.B, cut, to); }
    else if (lead(from) === st.current) scheduleSteps(st, st.current, from, Math.min(to, stopA));
    else scheduleSteps(st, lead(from), from, to);
    scheduledTo = to;

    // A riser into each groove swap (bar 9 of a blend) or into the drop after an echo-out.
    const m = st.next;
    if (m && !m.bridge && !risers.has(m) && settings.amount >= 20 && !(drumsEnough(m.A.t) && drumsEnough(m.B.t))) {
      const bar = m.style === "blend" ? 240 / m.A.s.meet : 240 / (m.A.t.analysis.bpm * m.A.s.rout);
      const hit = m.style === "blend" ? m.tSwap : m.tIn;
      if (hit - 4 * bar > now) { riser(hit - 4 * bar, hit, 0.5 + settings.amount / 200); risers.add(m); }
    }
  }, 25);
})();
