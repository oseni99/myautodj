// What both pages share: your songs, which are ticked for the set, playlist songs still on their way,
// and the jam you host. mix.js reads ctx, tracks, STEMS, fmt, esc, plannable, seen and excluded from here.
// Each page defines refresh(), which calls loadTracks() and then draws.
const API = "";
const STEMS = ["drums", "bass", "other", "vocals"];
let tracks = [];
const esc = s => String(s).replace(/[&<>"]/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
const fmt = s => s == null ? "–" : `${Math.floor(s / 60)}:${String(Math.floor(s % 60)).padStart(2, "0")}`;
// Analysed enough to place in the set; it can play once its status is "ready" (stems split).
const plannable = t => t.analysis?.camelot && t.status !== "error";
const youtubeIds = t => t?.youtube_ids ?? (t?.youtube_id ? [t.youtube_id] : []);

const ctx = new AudioContext();
if (navigator.audioSession) navigator.audioSession.type = "playback";  // iPhone: play like a music app, even with the silent switch on

// Only the session response selects account storage. The readable cookie is a label.
let me = null, identityVerified = false, libraryState = "loading";
let INCOMING, PICKED;
function storeKey(key) {
  if (!identityVerified) throw new Error("Account is not verified");
  return me ? `edge1:${me}:${key}` : key;
}
async function accountFetch(url, options = {}) {
  if (!identityVerified) throw new Error("Account is not verified");
  const r = await fetch(url, { ...options, headers: { ...options.headers, "X-Mydj-Account": me ?? "" } });
  const owner = r.headers?.get("X-Mydj-User");
  if (owner != null && owner !== (me ?? "")) {
    libraryStatus("failed");
    location.reload();
    throw new Error("Account changed");
  }
  return r;
}
async function boundedFetch(url, options = {}) {
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 45000);
  try { return await (url === API + "/api/me" ? fetch : accountFetch)(url, { ...options, signal: controller.signal }); }
  finally { clearTimeout(timeout); }
}
function libraryStatus(state) {
  if (libraryState === state) return;
  libraryState = state;
  window.drawLibraryStatus?.(state);
}
async function verifyIdentity() {
  const r = await boundedFetch(API + "/api/me");
  if (r.status === 401) { location.replace("/login"); throw new Error("Sign in required"); }
  if (!r.ok) throw new Error("Couldn't verify your account");
  const identity = await r.json();
  if (!identity || !(identity.name === null || typeof identity.name === "string" && identity.name)) throw new Error("Invalid account");
  me = identity.name;
  identityVerified = true;
  INCOMING = storeKey("incoming"); PICKED = storeKey("picked");
  try { incoming = JSON.parse(localStorage.getItem(INCOMING) || "[]"); } catch {}
  if (!Array.isArray(incoming)) incoming = [];
  try { picked = new Set(JSON.parse(localStorage.getItem(PICKED) || "[]")); } catch {}
  return identity;
}
let identityReady = verifyIdentity();
identityReady.catch(() => libraryStatus("failed"));
// Playlist songs that join the mix by themselves once they're analysed.
let incoming = [];
const saveIncoming = () => { if (!identityVerified) return; try { localStorage.setItem(INCOMING, JSON.stringify(incoming)); } catch {} };
window.addIncoming = items => {
  if (libraryState !== "ready") return;
  for (const i of items) if (!incoming.some(x => x.id === i.id)) incoming.push(i);
  saveIncoming(); refresh();
};
// Songs left out of the mix: every song until you tick it. Your ticks are
// remembered in this browser.
let picked = new Set();
const excluded = new Set(), seen = new Set();
const inMix = t => {
  if (!seen.has(t.id)) { seen.add(t.id); if (!picked.has(t.id)) excluded.add(t.id); }
  return !excluded.has(t.id);
};
const savePicks = () => { if (!identityVerified) return; try { localStorage.setItem(PICKED, JSON.stringify([...seen].filter(id => !excluded.has(id)))); } catch {} };

// The last library this phone saw for this account, shown dimmed and read-only while the app wakes
// (row 10 in docs/decisions.md). Only what the list and the set summary draw.
const slim = t => ({ id: t.id, title: t.title, youtube_id: t.youtube_id, youtube_ids: t.youtube_ids, status: t.status,
  stem_seconds: t.stem_seconds, analysis: t.analysis && { camelot: t.analysis.camelot, duration: t.analysis.duration } });
let rememberedSaved = "";
function saveRemembered() {
  const text = JSON.stringify(tracks.map(slim));
  if (text === rememberedSaved) return;
  rememberedSaved = text;
  try { localStorage.setItem(storeKey("library"), text); } catch {}
}
function rememberedLibrary() {
  try { const list = JSON.parse(localStorage.getItem(storeKey("library")) || "null"); return Array.isArray(list) && list.length ? list : null; }
  catch { return null; }
}

// Adopt both responses together so a failed jam lookup cannot submit a saved library queue.
let loadingTracks = null, startedLibrary = false;
function ownedResponse(r) {
  if (r.status === 401) { location.replace("/login"); throw new Error("Sign in required"); }
  if (!r.ok) throw new Error("Couldn't load your library");
  const owner = r.headers.get("X-Mydj-User");
  if (owner === null) throw new Error("Missing account identity");
  if (owner !== (me ?? "")) { location.reload(); throw new Error("Account changed"); }
}
function adoptJam(jam) {
  window.jam = jam;
  window.jamCode = jam?.code;
  window.jamSongs = jam?.tracks ?? null;
  window.jamBy = new Map(jam?.songs.map(s => [s.id, s.by]) ?? []);
}
async function loadJam() {
  try {
    const r = await boundedFetch(API + "/api/jams/mine");
    ownedResponse(r);
    return { jam: await r.json() };
  } catch { return null; }
}
function loadTracks() {
  if (loadingTracks) return loadingTracks;
  if (libraryState === "failed") return Promise.resolve(false);
  loadingTracks = (async () => {
    try {
      await identityReady;
      if (libraryState !== "ready" && !tracks.length) {
        const remembered = rememberedLibrary();
        if (remembered) { tracks = remembered; window.showRemembered?.(); }
      }
      if (!startedLibrary) {
        startedLibrary = true;
        boundedFetch(API + "/api/library/start", { method: "POST" }).catch(() => {});
      }
      const r = await boundedFetch(API + "/api/tracks");
      ownedResponse(r);
      const hosted = me ? await loadJam() : { jam: null };
      if (!hosted) throw new Error("Couldn't load your jam");
      const nextTracks = await r.json();
      if (!Array.isArray(nextTracks)) throw new Error("Invalid library");
      tracks = nextTracks;
      saveRemembered();
      adoptJam(hosted.jam);
      libraryStatus("ready");
      const joined = tracks.filter(t => plannable(t) && incoming.some(i => youtubeIds(t).includes(i.id)));
      if (joined.length) {
        for (const t of joined) { seen.add(t.id); excluded.delete(t.id); }
        incoming = incoming.filter(i => !joined.some(t => youtubeIds(t).includes(i.id)));
        savePicks(); saveIncoming();
      }
      const jam = window.jam, st = window.mixState?.(), now = st?.running ? st.current?.t.id ?? null : null;
      if (jam && now !== jam.now)
        accountFetch(`/api/jams/${jam.code}/now`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id: now }) }).catch(() => {});
      return true;
    } catch {
      if (libraryState !== "ready") libraryStatus("failed");
      return false;
    }
  })().finally(() => { loadingTracks = null; });
  return loadingTracks;
}
function retryLibrary() {
  if (loadingTracks) return;
  libraryStatus("loading");
  if (!identityVerified) {
    identityReady = verifyIdentity();
    identityReady.then(identity => window.showIdentity?.(identity)).catch(() => libraryStatus("failed"));
  }
  return refresh();
}

// Not while the tab is hidden: each request keeps the cloud app (and its bill) running. And not while
// the last one is still out: waking the app takes about 12 s, and the ticks would pile up behind it.
let refreshing = false;
async function poll() {
  if (document.hidden || refreshing || libraryState !== "ready") return;
  refreshing = true;
  try { await refresh(); } catch {} finally { refreshing = false; }
}
setInterval(poll, 2000);
document.addEventListener("visibilitychange", poll);
