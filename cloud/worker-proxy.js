// mydj at dj.cmdsocialapp.com: a Cloudflare Worker that forwards every request to the Modal app
// and passes its answer back, so the address and the sign-in cookie stay on this domain.
// Modal's own custom domains need its Team plan. Paste this into the Worker in the Cloudflare
// dashboard (Workers & Pages > mydj > Edit code), with dj.cmdsocialapp.com as its custom domain.
const ORIGIN = "https://oseni99--mydj-web-web.us-east.modal.run";

export default {
  async fetch(request) {
    const url = new URL(request.url);
    const headers = new Headers(request.headers);
    headers.delete("host");  // the Modal app routes by its own hostname
    const res = await fetch(ORIGIN + url.pathname + url.search, {
      method: request.method, headers, body: request.body,
      redirect: "manual",  // the browser follows redirects itself (to /login, or to R2 for audio)
    });
    const location = res.headers.get("location");
    if (!location?.startsWith(ORIGIN)) return res;
    const out = new Response(res.body, res);  // a redirect built from the Modal address comes back to this one
    out.headers.set("location", url.origin + location.slice(ORIGIN.length));
    return out;
  },
};
