// Set planner: picks the song order for a set shape by scoring every
// song-to-song step on tempo gap, key match, energy direction and genre.
window.SHAPES = {
  build: "Build up (calm → peak)",
  steady: "Steady (smoothest transitions)",
  down: "Wind down (peak → calm)",
  afro2ama: "Journey: Afrobeats → Amapiano",
  ama2afro: "Journey: Amapiano → Afrobeats",
};

// How song b's tempo best lines up with a's, straight or with b in half or double time
// (a 75 BPM rap beat runs against a 150 BPM drill beat two-for-one).
// `f`: b's tempo × f is what gets matched to a's.
window.tempoMatch = (a, b) => [1, 0.5, 2]
  .map(f => ({ f, gap: Math.abs(Math.log(b.analysis.bpm * f / a.analysis.bpm)) }))
  .reduce((x, y) => y.gap < x.gap - 0.01 ? y : x);

// How a blend between two songs is sized. A short song (under 2:30) or a slow
// tempo (16 bars over 45 s) gets an 8-bar blend instead of 16, and a short song
// may be stretched 5% instead of 8%, so it still mostly plays as itself.
// Seconds of a song the mix can use: the whole song, or the first 4.5 minutes that have stems.
window.playable = t => Math.min(t.analysis.duration, t.stem_seconds ?? t.analysis.duration);

window.blendShape = (a, b) => {
  const short = Math.min(playable(a), playable(b)) < 150, stretch = short ? 0.05 : 0.08;
  return { bars: short || 16 * 240 / a.analysis.bpm > 45 ? 8 : 16, maxGap: Math.log((1 + stretch) / (1 - stretch)) };
};

// Genres that mix well together share a family.
window.GENRE_NAMES = { afrobeats: "Afrobeats", amapiano: "Amapiano", hiphop: "Hip-hop/rap", rnb: "R&B", dancehall: "Dancehall", house: "House", pop: "Pop", other: "Other" };
window.GENRE_FAMILY = { afrobeats: "afro", dancehall: "afro", amapiano: "dance", house: "dance", hiphop: "urban", rnb: "urban", pop: "pop", other: "other" };

window.planOrder = (() => {
  const BLEND_GAP = Math.log(1.174); // widest tempo gap a blend can cover (two 8% rides)

  const genreOf = t => t.genre ?? t.analysis.genre_guess ?? "afrobeats";

  // Camelot wheel distance: 0 = same key, 0.2 = neighbour or relative key, 1 = clash.
  function keyCost(a, b) {
    const m1 = /^(\d+)([AB])$/.exec(a), m2 = /^(\d+)([AB])$/.exec(b);
    if (!m1 || !m2) return 0.5;
    const dn = Math.min((+m1[1] - +m2[1] + 12) % 12, (+m2[1] - +m1[1] + 12) % 12), same = m1[2] === m2[2];
    if (dn === 0) return same ? 0 : 0.2;
    if (dn === 1) return same ? 0.2 : 0.6;
    if (dn === 2 && same) return 0.6;
    return 1;
  }
  const keyWord = c => c === 0 ? "same key" : c <= 0.2 ? "compatible key" : c <= 0.6 ? "nearby key" : "key clash";

  // Energy 0..1 within this set: average rank of tempo, drum density and low-end loudness.
  function energies(songs) {
    const rank = f => {
      const v = songs.map(f), s = [...v].sort((a, b) => a - b);
      return v.map(x => songs.length > 1 ? s.indexOf(x) / (songs.length - 1) : 0.5);
    };
    const r1 = rank(t => t.analysis.bpm);
    const r2 = rank(t => t.analysis.drum_density ?? 0);
    const r3 = rank(t => ((t.analysis.drums_db ?? -20) + (t.analysis.bass_db ?? -20)) / 2);
    return new Map(songs.map((t, i) => [t.id, (r1[i] + r2[i] + r3[i]) / 3]));
  }

  function stepCost(a, b, shape, E) {
    const { gap, f } = tempoMatch(a, b), { maxGap } = blendShape(a, b);
    const tempo = gap / BLEND_GAP + (gap > maxGap ? 3 : 0); // a reset costs a lot
    const key = keyCost(a.analysis.camelot, b.analysis.camelot);
    const ea = E.get(a.id), eb = E.get(b.id), ga = genreOf(a), gb = genreOf(b);
    let energy = 0, genre = 0;
    // Energy going the wrong way outweighs a key clash, because the set's shape comes first.
    if (shape === "build") energy = 4 * Math.max(0, ea - eb);
    else if (shape === "down") energy = 4 * Math.max(0, eb - ea);
    else if (shape === "steady") energy = Math.abs(eb - ea);
    else {
      const [from, to] = shape === "afro2ama" ? ["afrobeats", "amapiano"] : ["amapiano", "afrobeats"];
      if (ga === to && gb === from) genre = 4; // never go back once the journey has crossed over
      if (ga === gb) energy = 2 * Math.max(0, ea - eb); // build within each genre
    }
    if (ga !== gb && (shape === "build" || shape === "steady" || shape === "down"))
      genre = GENRE_FAMILY[ga] === GENRE_FAMILY[gb] ? 0.3 : 1; // a neighbouring genre is fine, a far one isn't
    return { total: tempo + 0.8 * key + energy + genre, gap, f, key, blend: gap <= maxGap };
  }

  // Tempo range of a song that could blend with both a and b, to suggest adding.
  function bridge(a, b) {
    const lo = Math.min(a.analysis.bpm, b.analysis.bpm), hi = Math.max(a.analysis.bpm, b.analysis.bpm), g = blendShape(a, b).maxGap;
    const from = Math.ceil(hi / Math.exp(g)), to = Math.floor(lo * Math.exp(g));
    return from <= to ? `; a song at ${from}–${to} BPM in between would blend both ways` : "";
  }

  function startScore(t, shape, E) {
    const e = E.get(t.id), g = genreOf(t);
    if (shape === "down") return -e;
    if (shape === "steady") return t.analysis.bpm;
    if (shape === "afro2ama") return (g === "afrobeats" ? 0 : 10) + e;
    if (shape === "ama2afro") return (g === "amapiano" ? 0 : 10) + e;
    return e; // a build starts with the calmest song
  }

  // `start`: the song the order must begin with (the one up next in a running mix).
  const plan = (songs, shape, start) => {
    if (songs.length < 2) return { order: songs, steps: [], energy: energies(songs) };
    const E = energies(songs);
    const first = start ?? [...songs].sort((a, b) => startScore(a, shape, E) - startScore(b, shape, E))[0];
    // Beam search over orders, keeping the cheapest partial sets.
    let beam = [{ path: [first], cost: 0 }];
    for (let step = 1; step < songs.length; step++) {
      const nextBeam = [];
      for (const { path, cost } of beam)
        for (const t of songs)
          if (!path.includes(t))
            nextBeam.push({ path: [...path, t], cost: cost + stepCost(path[path.length - 1], t, shape, E).total });
      nextBeam.sort((a, b) => a.cost - b.cost);
      beam = nextBeam.slice(0, 200);
    }
    return { order: beam[0].path, ...describe(beam[0].path, shape, E) };
  };
  plan.describe = describe;
  plan.keyCost = keyCost;
  return plan;

  // Notes for each step of an order (also used for a running mix's live order).
  function describe(order, shape, E = energies(order)) {
    const steps = order.slice(1).map((b, i) => {
      const a = order[i], c = stepCost(a, b, shape, E), de = E.get(b.id) - E.get(a.id);
      const loose = [a, b].find(t => t.analysis.groove === false); // the mixer crossfades these, whatever the tempo
      const how = loose ? `crossfade (${loose.analysis.groove_note})`
        : c.blend ? `blend${c.f === 1 ? "" : c.f < 1 ? " (half time)" : " (double time)"}`
        : `${window.bigJumpStyle?.(a, b) === "bridge" ? "beat bridge" : "echo-out"} (too far to blend${bridge(a, b)})`;
      return {
        blend: c.blend && !loose,
        note: `${a.analysis.bpm.toFixed(0)}→${b.analysis.bpm.toFixed(0)} BPM ${how}` +
          ` · ${keyWord(c.key)} (${a.analysis.camelot}→${b.analysis.camelot})` +
          ` · energy ${Math.abs(de) < 0.03 ? "level" : de > 0 ? "up" : "down"}` +
          (genreOf(a) !== genreOf(b) ? ` · ${genreOf(a)} → ${genreOf(b)}` : ""),
      };
    });
    return { steps, energy: E };
  }
})();
window.genreOf = t => t.genre ?? t.analysis?.genre_guess ?? "afrobeats";
