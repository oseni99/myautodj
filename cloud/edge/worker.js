import {authenticate, session, sameOrigin, json, AuthError, admin, rateLimit} from './auth.js';
import {assertion} from './identity.js';

async function proxy(request, env, name, purpose = 'user') {
  const origin = new URL(env.MODAL_ORIGIN);
  const local = env.LOCAL_TEST === 'true' && origin.hostname === '127.0.0.1';
  if (origin.protocol !== 'https:' && !local) throw new Error('Invalid backend origin.');
  // Modal refuses requests without its proxy key before starting a container (cloud/web.py).
  if (!local && !(env.MODAL_KEY && env.MODAL_SECRET)) throw new Error('Backend proxy key is not configured.');
  const url = new URL(request.url), headers = new Headers(request.headers);
  headers.delete('host'); headers.delete('Cookie'); headers.delete('X-Mydj-Identity'); headers.delete('Modal-Key'); headers.delete('Modal-Secret');
  if (env.MODAL_KEY) { headers.set('Modal-Key', env.MODAL_KEY); headers.set('Modal-Secret', env.MODAL_SECRET); }
  headers.set('X-Mydj-Identity', await assertion(env, request, name, purpose));
  const response = await fetch(origin.origin + url.pathname + url.search, {
    method: request.method, headers, body: request.body, redirect: 'manual', signal: AbortSignal.timeout(90000),
  });
  const out = new Response(response.body, response);
  out.headers.set('Cache-Control', 'no-store');
  const location = out.headers.get('Location');
  if (location?.startsWith(origin.origin + '/')) out.headers.set('Location', url.origin + location.slice(origin.origin.length));
  return out;
}
async function asset(request, env, path) {
  const url = new URL(request.url); url.pathname = path; url.search = '';
  const response = await env.ASSETS.fetch(new Request(url, {method: request.method, headers: request.headers}));
  const out = new Response(response.body, response);
  const versioned = /^\/web\/[^/]+\.[a-f0-9]{12}\.[a-z0-9]+$/.test(path);
  out.headers.set('Cache-Control', versioned ? 'public, max-age=31536000, immutable' : 'no-cache');
  return out;
}
export default {
  async fetch(request, env) {
    try {
      const url = new URL(request.url), path = url.pathname;
      if (['/api/login', '/api/signup', '/api/logout', '/api/me'].includes(path)) {
        if (request.method !== (path === '/api/me' ? 'GET' : 'POST')) return json({detail: 'Method not allowed'}, 405);
        return await authenticate(request, env, path);
      }
      if (path === '/api/wake') {
        if (request.method !== 'POST') return json({detail: 'Method not allowed'}, 405);
        sameOrigin(request);
        await rateLimit(env.WAKE_LIMITER, request, 'wake');
        return await proxy(request, env, '', 'wake');
      }
      if ((request.method === 'GET' || request.method === 'HEAD') && ['/web/icon-512.png', '/web/apple-touch-icon.png'].includes(path))
        return asset(request, env, path);
      if ((request.method === 'GET' || request.method === 'HEAD') && path === '/login') return asset(request, env, '/login.html');
      if ((request.method === 'GET' || request.method === 'HEAD') && /^\/web\/[a-zA-Z0-9_-]+\.[a-f0-9]{12}\.(?:js|css|png)$/.test(path))
        return asset(request, env, path);
      const appPage = path === '/' || /^\/jam\/[a-z0-9]{1,16}$/.test(path);
      const benchAsset = /^\/web\/(?:library|order|mix|beats|youtube)\.js$/.test(path) || path === '/web/app.css';
      const backend = path.startsWith('/api/') || path.startsWith('/data/') || path === '/bench' || benchAsset;
      if (!appPage && !backend) return json({detail: 'Not found'}, 404);
      const account = await session(request, env);
      if (!account) {
        if (appPage || path === '/bench') return new Response(null, {status: 303, headers: {
          Location: '/login' + (path.startsWith('/jam/') ? `?next=${encodeURIComponent(path)}` : ''), 'Cache-Control': 'no-store',
        }});
        return json({detail: 'Not signed in'}, 401);
      }
      const expectedAccount = request.headers.get('X-Mydj-Account');
      if (expectedAccount !== null && expectedAccount !== account.name) {
        const response = json({detail: 'Account changed. Reload the app.'}, 409);
        response.headers.set('X-Mydj-User', account.name);
        return response;
      }
      if (appPage && ['GET', 'HEAD'].includes(request.method)) {
        const response = await asset(request, env, path === '/' ? '/index.html' : '/jam.html');
        response.headers.set('Cache-Control', 'no-store');
        return response;
      }
      if (appPage) return json({detail: 'Method not allowed'}, 405);
      if ((path === '/bench' || benchAsset) && !admin(env, account.name)) return json({detail: 'Not found'}, 404);
      if (!['GET', 'HEAD'].includes(request.method)) sameOrigin(request);
      return await proxy(request, env, account.name);
    } catch (error) {
      if (error instanceof AuthError) return json({detail: error.message}, error.status);
      return json({detail: 'Service unavailable. Try again.'}, 503);
    }
  },
};
