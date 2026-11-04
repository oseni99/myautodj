const encode = value => btoa(value).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
export async function assertion(env, request, name, purpose = 'user') {
  if (!env.MYDJ_KEY) throw new Error('Backend identity signing is not configured.');
  const url = new URL(request.url);
  const payload = encode(JSON.stringify({sub: name, method: request.method, path: decodeURIComponent(url.pathname).split('/').map(encodeURIComponent).join('/') + url.search,
    purpose, exp: Math.floor(Date.now() / 1000) + 120}));
  const encoder = new TextEncoder();
  const key = await crypto.subtle.importKey('raw', encoder.encode(env.MYDJ_KEY), {name: 'HMAC', hash: 'SHA-256'}, false, ['sign']);
  const signature = await crypto.subtle.sign('HMAC', key, encoder.encode('mydj-edge-v1.' + payload));
  return payload + '.' + [...new Uint8Array(signature)].map(x => x.toString(16).padStart(2, '0')).join('');
}
