import {timingSafeEqual} from 'node:crypto';
import {passwordHash} from './password.js';
export class AuthError extends Error {
  constructor(message, status = 400) { super(message); this.status = status; }
}
const COOKIE = 'mydj_session', LIFETIME = 30 * 86400;
export const now = () => Math.floor(Date.now() / 1000);
export const hex = bytes => [...new Uint8Array(bytes)].map(x => x.toString(16).padStart(2, '0')).join('');
export const digest = async value => hex(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(value)));
export const json = (data, status = 200) => Response.json(data, {status, headers: {'Cache-Control': 'no-store'}});
export const admin = (env, name) => (env.MYDJ_ADMINS || '').split(',').map(x => x.trim().toLowerCase()).includes(name);
export function sameOrigin(request) {
  if (request.headers.get('Origin') !== new URL(request.url).origin) throw new AuthError('Request origin is not allowed.', 403);
}
export async function rateLimit(binding, request, purpose) {
  if (!binding) throw new AuthError('Service unavailable. Try again.', 503);
  const key = `${purpose}:${request.headers.get('CF-Connecting-IP') || 'unknown'}`;
  if (!(await binding.limit({key})).success) throw new AuthError('Too many attempts. Try again shortly.', 429);
}
function token(request) {
  const value = request.headers.get('Cookie')?.split(';').map(x => x.trim()).find(x => x.startsWith(COOKIE + '='))?.slice(COOKIE.length + 1);
  return /^[a-f0-9]{64}$/.test(value || '') ? value : null;
}
export async function session(request, env) {
  const value = token(request);
  if (!value) return null;
  return env.DB.prepare(`SELECT a.name FROM sessions s JOIN accounts a ON a.name=s.name
    WHERE s.token_hash=? AND s.expires>?`).bind(await digest(value), now()).first();
}
export async function credentialsBody(request) {
  if (Number(request.headers.get('Content-Length')) > 4096) throw new AuthError('Request is too large.', 413);
  const reader = request.body?.getReader();
  if (!reader) throw new AuthError('Fill in your username and password.');
  const chunks = []; let size = 0;
  while (true) {
    const {value, done} = await reader.read(); if (done) break;
    size += value.byteLength;
    if (size > 4096) { await reader.cancel(); throw new AuthError('Request is too large.', 413); }
    chunks.push(value);
  }
  const body = new Uint8Array(size); let at = 0;
  for (const chunk of chunks) { body.set(chunk, at); at += chunk.byteLength; }
  return body;
}
function cookies(response, value, name, age) {
  response.headers.append('Set-Cookie', `${COOKIE}=${value}; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=${age}`);
  response.headers.append('Set-Cookie', `mydj_name=${name}; Path=/; Secure; SameSite=Lax; Max-Age=${age}`);
  response.headers.append('Set-Cookie', 'mydj_user=; Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=0');
  return response;
}
export async function authenticate(request, env, path) {
  if (path === '/api/me') {
    const account = await session(request, env);
    if (!account) throw new AuthError('Not signed in', 401);
    const response = json({name: account.name, admin: admin(env, account.name)});
    response.headers.append('Set-Cookie', `mydj_name=${account.name}; Path=/; Secure; SameSite=Lax; Max-Age=${LIFETIME}`);
    return response;
  }
  sameOrigin(request);
  if (path === '/api/logout') {
    const value = token(request);
    if (value) await env.DB.prepare('DELETE FROM sessions WHERE token_hash=?').bind(await digest(value)).run();
    return cookies(json({ok: true}), '', '', 0);
  }
  await rateLimit(env.AUTH_LIMITER, request, 'auth');
  let data;
  try { data = JSON.parse(new TextDecoder().decode(await credentialsBody(request))); }
  catch (error) { if (error instanceof AuthError) throw error; throw new AuthError('Invalid sign-in request.'); }
  const name = typeof data?.name === 'string' ? data.name.trim().toLowerCase() : '';
  if (!/^[a-z0-9_-]{1,32}$/.test(name) || typeof data?.password !== 'string' || data.password.length < 6 || data.password.length > 256)
    throw new AuthError('Use a valid username and a password of 6 to 256 characters.');
  if (path === '/api/signup') {
    if (env.SIGNUPS_ENABLED !== 'true') throw new AuthError('Sign-up is temporarily closed.', 403);
    if (typeof data.invite !== 'string' || !env.MYDJ_INVITE || await digest(data.invite) !== await digest(env.MYDJ_INVITE))
      throw new AuthError("That invite word isn't right.", 403);
    if (admin(env, name)) throw new AuthError('That username is reserved.', 409);
    const salt = hex(crypto.getRandomValues(new Uint8Array(16)));
    const result = await env.DB.prepare('INSERT INTO accounts(name,salt,password_hash) VALUES (?,?,?) ON CONFLICT(name) DO NOTHING')
      .bind(name, salt, passwordHash(data.password, salt)).run();
    if (result.meta.changes !== 1) throw new AuthError('That username is taken.', 409);
  } else {
    const account = await env.DB.prepare('SELECT salt,password_hash FROM accounts WHERE name=?').bind(name).first();
    if (!account || !timingSafeEqual(Buffer.from(passwordHash(data.password, account.salt), 'hex'), Buffer.from(account.password_hash, 'hex')))
      throw new AuthError('Wrong username or password.', 401);
  }
  const value = hex(crypto.getRandomValues(new Uint8Array(32)));
  await env.DB.batch([
    env.DB.prepare('DELETE FROM sessions WHERE expires<=?').bind(now()),
    env.DB.prepare('INSERT INTO sessions(token_hash,name,expires) VALUES (?,?,?)').bind(await digest(value), name, now() + LIFETIME),
  ]);
  const next = typeof data.next === 'string' && /^\/jam\/[a-z0-9]{1,16}$/.test(data.next) ? data.next : '/';
  return cookies(json({name, next}), value, name, LIFETIME);
}
