// Song titles as people read them, shared by the app and the jam page.
// "Burna Boy - Last Last [7EgcG5Jy-yI].m4a" -> title "Last Last", artist "Burna Boy".
function songName(t) {
  // Also drops "[Official Music Video]", "(Audio)", site tags like "(JustNaija.com)" and copy numbers like "(1)".
  const n = String(t.title).replace(/\.[a-z0-9]{2,4}$/i, "").replace(/\[[\w-]{8,}\]/g, "").replace(/_+/g, " ")
    .replace(/[[(](?:[^\])]*\b(?:official|audio|video|visuali[sz]er|lyrics?)\b[^\])]*|\s*\d+\s*|[^\])]*\.(?:com|net|ng)\b[^\])]*)[\])]/gi, "")
    .replace(/\s+/g, " ").trim();
  const i = n.indexOf(" - ");
  return i > 0 ? { title: n.slice(i + 3).trim(), artist: n.slice(0, i).trim() } : { title: n, artist: "" };
}
