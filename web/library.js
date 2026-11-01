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

const ctx = new AudioContext();
if (navigator.audioSession) navigator.audioSession.type = "playback";  // iPhone: play like a music app, even with the silent switch on

// Each person's queued songs and ticks are kept under their name, so whoever signs in next on this
// browser never inherits them. The server sets the readable mydj_name cookie; locally there's none.
const cookieName = () => (document.cookie.match(/(?:^|; )mydj_name=([^;]*)/) || [])[1] || "";
const me = cookieName();
function storeKey(key) {
  const mine = me ? `${key}:${me}` : key;
  try {  // lists saved before names existed belong to whoever signs in first
    if (mine !== key && localStorage.getItem(key) && !localStorage.getItem(mine)) {
      localStorage.setItem(mine, localStorage.getItem(key)); localStorage.removeItem(key);
    }
  } catch {}
  return mine;
}
const INCOMING = storeKey("incoming"), PICKED = storeKey("picked");
// Playlist songs that join the mix by themselves once they're analysed.
let incoming = [];
try { incoming = JSON.parse(localStorage.getItem(INCOMING) || "[]"); } catch {}
const saveIncoming = () => { try { localStorage.setItem(INCOMING, JSON.stringify(incoming)); } catch {} };
window.addIncoming = items => {
  for (const i of items) if (!incoming.some(x => x.id === i.id)) incoming.push(i);
  saveIncoming(); refresh();
};
// Songs left out of the mix: every song until you tick it. Your ticks are
// remembered in this browser.
let picked = new Set();
try { picked = new Set(JSON.parse(localStorage.getItem(PICKED) || "[]")); } catch {}
const excluded = new Set(), seen = new Set();
const inMix = t => {
  if (!seen.has(t.id)) { seen.add(t.id); if (!picked.has(t.id)) excluded.add(t.id); }
  return !excluded.has(t.id);
};
const savePicks = () => { try { localStorage.setItem(PICKED, JSON.stringify([...seen].filter(id => !excluded.has(id)))); } catch {} };

// Fetches your songs and jam. False when the response cannot be used by this page.
async function loadTracks() {
  const r = await fetch(API + "/api/tracks");
  if (r.status === 401) { location.replace("/login"); return false; }
  if (!r.ok) return false;
  const owner = r.headers.get("X-Mydj-User");
  if (owner === null) return false;
  // Check the account that owns these songs, not a readable cookie another tab can change.
  if (owner !== me) { location.reload(); return false; }
  tracks = await r.json();
  // Tick before inMix first sees the track, or it would start unticked.
  const joined = tracks.filter(t => plannable(t) && incoming.some(i => i.id === t.youtube_id));
  if (joined.length) {
    for (const t of joined) { seen.add(t.id); excluded.delete(t.id); }
    incoming = incoming.filter(i => !joined.some(t => t.youtube_id === i.id));
    savePicks(); saveIncoming();
  }
  if (me) await loadJam();
  return true;
}

// While you host a jam, the set is the jam's songs (mix.js reads window.jamSongs) and YouTube
// adds go to the jam (window.jamCode). Signed in only: guests need accounts.
async function loadJam() {
  let jam;
  try {
    const r = await fetch(API + "/api/jams/mine");
    if (r.status === 401) { location.replace("/login"); return; }  // signed out
    if (r.status === 403) jam = null;  // sign-in off (a local copy): jams need sign-in, so there's none
    else if (!r.ok) return;
    else jam = await r.json();
  } catch { return; }
  window.jam = jam;
  window.jamCode = jam?.code;
  window.jamSongs = jam?.tracks ?? null;
  window.jamBy = new Map(jam?.songs.map(s => [s.id, s.by]) ?? []);  // who added each song
  if (!jam) return;
  const st = window.mixState?.(), now = st?.running ? st.current?.t.id ?? null : null;
  if (now !== jam.now)  // what the guests' pages show as playing
    fetch(`/api/jams/${jam.code}/now`, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ id: now }) });
}

// Not while the tab is hidden: each request keeps the cloud app (and its bill) running. And not while
// the last one is still out: waking the app takes about 12 s, and the ticks would pile up behind it.
let refreshing = false;
async function poll() {
  if (document.hidden || refreshing) return;
  refreshing = true;
  try { await refresh(); } finally { refreshing = false; }
}
setInterval(poll, 2000);
document.addEventListener("visibilitychange", poll);
