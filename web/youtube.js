// YouTube search box: shows ranked results and has the helper download the audio.
// While the page sets window.jamCode, songs go to that jam instead of your library.
(() => {
  const $ = id => document.getElementById(id);
  let results = [], state = {}, fromLink = false, note = "", resultsJam = "", searchId = 0;
  const key = (id, jam = window.jamCode ?? "") => `${jam}:${id}`;

  $("ytForm").onsubmit = async e => {
    e.preventDefault();
    const q = $("ytQ").value.trim(), jam = window.jamCode ?? "";
    if (!q) return;
    const id = ++searchId;
    $("ytResults").innerHTML = "<p class=muted>Searching…</p>";
    try {
      const res = await accountFetch(`/api/youtube/search?q=${encodeURIComponent(q)}${jam ? `&jam=${encodeURIComponent(jam)}` : ""}`);
      if (!res.ok) {
        const error = await res.json();
        if (id === searchId && jam === (window.jamCode ?? "")) $("ytResults").innerHTML = `<p class=err>${esc(error.detail ?? "Search failed.")}</p>`;
        return;
      }
      const found = await res.json();
      if (id !== searchId || jam !== (window.jamCode ?? "")) return;
      results = found; resultsJam = jam;
      for (const r of results) if (!r.in_library && state[key(r.id, jam)]?.status === "done") delete state[key(r.id, jam)];
      const n = JSON.parse(res.headers.get("X-Import-Note") || "null");
      note = n ? `${n.source} playlist '${n.playlist}': ${n.matched} of ${n.found} songs matched on YouTube; ${n.skipped} skipped.`
        + (n.capped ? ` ${n.source} shows at most ${n.found} songs, so a longer playlist was cut short.` : "") : "";
      fromLink = q.startsWith("http");
      render();
    } catch {
      if (id !== searchId || jam !== (window.jamCode ?? "")) return;
      $("ytResults").innerHTML = "<p class=err>Search failed. Is the helper running?</p>";
    }
  };

  function button(r) {
    const s = state[key(r.id)];
    if (r.in_library || s?.status === "done") return `<button disabled>${window.jamCode ? "In the jam" : "In library"}</button>`;
    if (s?.status === "submitting") return `<button disabled>Adding…</button>`;
    if (s?.status === "queued") return `<button disabled>Queued</button>`;
    if (s?.status === "finding") return `<button disabled>Finding audio…</button>`;
    if (s?.status === "downloading") return `<button disabled>Downloading ${Math.round(s.progress * 100)}%</button>`;
    if (s?.status === "saving") return `<button disabled>Saving…</button>`;
    return `<button data-add="${r.id}">${s?.status === "error" ? "Retry" : "Add"}</button>`;
  }

  function render() {
    if (resultsJam !== (window.jamCode ?? "")) { $("ytResults").innerHTML = ""; return; }
    const head = note ? `<p class=muted>${esc(note)}</p>` : "";
    if (!results.length) { $("ytResults").innerHTML = head + "<p class=muted>No results.</p>"; return; }
    const addable = results.filter(r => !r.in_library && (!state[key(r.id)] || state[key(r.id)].status === "error"));
    const addAll = fromLink ? `<p><button id="ytAddAll">Add all ${results.length} to the mix</button></p>` : "";
    $("ytResults").innerHTML = head + addAll + "<table>" + results.map(r => {
      const good = r.labels.some(l => l.startsWith("official audio"));
      const warn = r.labels.filter(l => !l.startsWith("official audio"));
      const s = state[key(r.id)];
      return `<tr><td style="width:130px">${button(r)}</td>
        <td><a href="${r.url}" target="_blank" rel="noopener">${esc(r.title)}</a>
        <br><span class=muted>${esc(r.channel ?? "")} · ${fmt(r.duration)}</span>
        ${good ? ` <b style="color:#080">✓ ${r.labels.find(l => l.startsWith("official audio"))}</b>` : ""}
        ${warn.length ? ` <span class=err>${warn.join(" · ")}</span>` : ""}
        ${s?.status === "error" ? `<br><span class=err>${esc(s.error)}</span>` : ""}
        ${s?.status === "done" ? `<br><span class=muted>${window.jamCode ? "Added to the jam: it joins the mix once it's prepared" : `Saved as ${esc(s.file)}: now analysing and splitting stems. Tick it under Songs to add it to the mix`}</span>` : ""}
        </td></tr>`;
    }).join("") + "</table>";
    for (const b of $("ytResults").querySelectorAll("button[data-add]")) b.onclick = () => add(b.dataset.add);
    if (addAll) $("ytAddAll").onclick = () => {
      if (!window.jamCode) window.addIncoming(results.map(r => ({ id: r.id, title: r.title })));
      addable.forEach(r => add(r.id));
    };
  }

  async function add(id) {
    const r = results.find(x => x.id === id), jam = window.jamCode ?? "";
    state[key(id, jam)] = { id, jam, status: "submitting" };
    render();
    try {
      const response = await accountFetch("/api/youtube/download", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ id, title: r?.title ?? "", jam }),
      });
      const body = await response.json();
      if (!response.ok) throw new Error(body.detail ?? "Couldn't add this song. Try again.");
      state[key(id, jam)] = body;
    } catch (error) { state[key(id, jam)] = { id, jam, status: "error", error: error.message }; }
    render();
  }

  // Follow download progress while anything is in flight.
  setInterval(async () => {
    const jams = new Set(Object.values(state).filter(s => ["queued", "finding", "downloading", "saving"].includes(s.status)).map(s => s.jam));
    for (const jam of jams) {
      const before = { ...state };
      const list = await (await accountFetch(`/api/youtube/downloads?jam=${encodeURIComponent(jam)}`)).json();
      for (const s of list) if (state[key(s.id, jam)] === before[key(s.id, jam)]) state[key(s.id, jam)] = s;
      for (const [k, s] of Object.entries(before))
        if (s.jam === jam && ["queued", "finding", "downloading", "saving"].includes(s.status)
          && state[k] === s && !list.some(d => d.id === s.id))
          state[k] = { ...s, status: "error", error: "Couldn't confirm this download. Please try again." };
    }
    render();
  }, 1000);
})();
