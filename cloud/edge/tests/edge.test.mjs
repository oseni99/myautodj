import test from 'node:test';
import assert from 'node:assert/strict';
import {createHmac} from 'node:crypto';
import {readFile,writeFile,mkdir,cp,mkdtemp,rm} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {execFileSync} from 'node:child_process';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import worker from '../worker.js';
import {session,credentialsBody,digest} from '../auth.js';
import {assertion} from '../identity.js';
import {SCRYPT,passwordHash} from '../password.js';
const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..');

const value='a'.repeat(64),cookie=`mydj_session=${value}`;
const DB={prepare(){return {bind(hash){return {async first(){return hash===await digest(value)?{name:'ann'}:null;},async run(){return {success:true};}};}};}};

test('sessions use opaque D1 tokens, not old signed or readable cookies',async()=>{
 assert.deepEqual(await session(new Request('https://dj.test/',{headers:{Cookie:cookie}}),{DB}),{name:'ann'});
 for(const value of ['mydj_user=ann.'+createHmac('sha256','test-key').update('ann').digest('hex'),'mydj_name=ann','mydj_session=invalid'])
  assert.equal(await session(new Request('https://dj.test/',{headers:{Cookie:value}}),{}),null);
});

test('identity and app work with Modal unavailable',async()=>{
 const env={DB,MYDJ_ADMINS:' ann ',ASSETS:{async fetch(){return new Response('App');}}};
 const headers={Cookie:cookie};
 const me=await worker.fetch(new Request('https://dj.test/api/me',{headers}),env);
 assert.equal(me.status,200);assert.deepEqual(await me.json(),{name:'ann',admin:true});
 assert.equal(me.headers.get('Cache-Control'),'no-store');
 assert.equal((await worker.fetch(new Request('https://dj.test/',{headers}),env)).status,200);
 const stale=await worker.fetch(new Request('https://dj.test/api/tracks',{headers:{...headers,'X-Mydj-Account':'bob'}}),env);
 assert.equal(stale.status,409);assert.equal(stale.headers.get('X-Mydj-User'),'ann');
});

test('logout clears old and new cookies without contacting Modal',async()=>{
 const response=await worker.fetch(new Request('https://dj.test/api/logout',{method:'POST',headers:{Origin:'https://dj.test'}}),{});
 assert.equal(response.status,200);assert.equal(response.headers.getSetCookie().length,3);
 for(const cookie of response.headers.getSetCookie())assert.match(cookie,/Max-Age=0/);
});

test('backend assertion binds identity to the exact request and purpose',async()=>{
 const token=await assertion({MYDJ_KEY:'test-key'},new Request('https://dj.test/api/tracks?order=new',{method:'POST'}),'ann');
 const [payload,signature]=token.split('.');
 assert.equal(signature,createHmac('sha256','test-key').update('mydj-edge-v1.'+payload).digest('hex'));
 const data=JSON.parse(Buffer.from(payload,'base64url'));
 assert.equal(data.path,'/api/tracks?order=new');assert.equal(data.method,'POST');assert.equal(data.sub,'ann');assert.equal(data.purpose,'user');
 assert(data.exp> Date.now()/1000 && data.exp<=Date.now()/1000+120);
});

test('fixed lower-cost hashes verify correctly and remain salted',()=>{
 assert.equal(SCRYPT.N,512);
 const a=passwordHash('secret1','00'.repeat(16)),b=passwordHash('secret1','11'.repeat(16));
 assert.equal(a.length,128);assert.notEqual(a,b);assert.notEqual(a,passwordHash('wrong-password','00'.repeat(16)));
});

test('public signup cannot claim configured admin names, including case and whitespace variants',async()=>{
 const env={MYDJ_ADMINS:' exampleadmin, OWNER ',MYDJ_INVITE:'test-invite',SIGNUPS_ENABLED:'true',
  AUTH_LIMITER:{async limit(){return {success:true};}},DB:{prepare(){assert.fail('reserved signup must not create an account');}}};
 for(const name of ['exampleadmin',' ExampleAdmin ','owner','OWNER']){
  const response=await worker.fetch(new Request('https://dj.test/api/signup',{method:'POST',headers:{Origin:'https://dj.test'},
   body:JSON.stringify({name,password:'secret1',invite:'test-invite'})}),env);
  assert.equal(response.status,409,name);
  assert.equal(response.headers.get('Set-Cookie'),null);
 }
});

test('a privately provisioned admin can still sign in',async()=>{
 const salt='00'.repeat(16),account={salt,password_hash:passwordHash('secret1',salt)};
 const env={MYDJ_ADMINS:'exampleadmin',AUTH_LIMITER:{async limit(){return {success:true};}},
  DB:{prepare(){return {bind(){return {async first(){return account;}};}};},async batch(){return [];}}};
 const response=await worker.fetch(new Request('https://dj.test/api/login',{method:'POST',headers:{Origin:'https://dj.test'},
  body:JSON.stringify({name:'exampleadmin',password:'secret1'})}),env);
 assert.equal(response.status,200);
 assert.match(response.headers.get('Set-Cookie'),/mydj_session=[a-f0-9]{64}/);
});

test('missing rate limiter fails closed and denied attempts never reach D1',async()=>{
 const request=()=>new Request('https://dj.test/api/login',{method:'POST',headers:{Origin:'https://dj.test'},body:'{}'});
 assert.equal((await worker.fetch(request(),{})).status,503);
 assert.equal((await worker.fetch(request(),{AUTH_LIMITER:{async limit(){return {success:false};}},DB:{prepare(){assert.fail('rate limit must precede database');}}})).status,429);
});

test('mutations reject foreign origins before reaching Modal',async()=>{
 for(const path of ['/api/login','/api/signup','/api/logout','/api/wake'])
  assert.equal((await worker.fetch(new Request('https://dj.test'+path,{method:'POST',headers:{Origin:'https://evil.invalid'}}),{})).status,403);
});

test('credential bodies have a bounded streaming size',async()=>{
 const valid=new Request('https://dj.test/api/login',{method:'POST',body:'{"name":"ann","password":"secret1"}'});
 assert.equal(new TextDecoder().decode(await credentialsBody(valid)),'{"name":"ann","password":"secret1"}');
 await assert.rejects(credentialsBody(new Request('https://dj.test/api/login',{method:'POST',body:'x'.repeat(4097)})),error=>error.status===413);
});

test('static sign-in does not query the account database or Modal',async()=>{
 let assets=0;
 const env={DB:{prepare(){assert.fail('static sign-in touched database');}},ASSETS:{async fetch(request){assets++;assert.equal(new URL(request.url).pathname,'/login.html');return new Response('<h1>Welcome back</h1>');}}};
 const response=await worker.fetch(new Request('https://dj.test/login'),env);
 assert.equal(response.status,200);assert.equal(assets,1);assert.equal(response.headers.get('Cache-Control'),'no-cache');
});

test('unlisted public paths cannot expose the bench, source, manifests or tests',async()=>{
 for(const path of ['/web/bench.html','/bench.html','/manifest.json','/web/tests/startup.test.cjs','/web/provider.js']){
  const response=await worker.fetch(new Request('https://dj.test'+path),{});
  assert.equal(response.status,404,path);
 }
});

test('missing database fails closed and forged readable cookies cannot authenticate',async()=>{
 assert.equal((await worker.fetch(new Request('https://dj.test/api/me',{headers:{Cookie:cookie}}),{})).status,503);
 const response=await worker.fetch(new Request('https://dj.test/api/tracks',{headers:{Cookie:'mydj_name=ann','X-Mydj-Identity':'forged'}}),{MYDJ_KEY:'test-key'});
 assert.equal(response.status,401);
});

test('build keeps old script bytes through repeated builds of the next release',async()=>{
 const dir=await mkdtemp(path.join(tmpdir(),'mydj-build-test-'));
 try{
  const edge=path.join(dir,'cloud/edge');await mkdir(edge,{recursive:true});
  await cp(path.join(root,'build.mjs'),path.join(edge,'build.mjs'));
  await cp(path.resolve(root,'../../web'),path.join(dir,'web'),{recursive:true});
  execFileSync(process.execPath,['build.mjs'],{cwd:edge});
  const manifestPath=path.join(edge,'public/manifest.json');
  const old=JSON.parse(await readFile(manifestPath,'utf8'));
  const oldLibrary=old.current.find(x=>x.startsWith('library.'));
  const oldBytes=await readFile(path.join(edge,'public/web',oldLibrary));
  const source=path.join(dir,'web/library.js');
  await writeFile(source,(await readFile(source,'utf8'))+'\n// Synthetic second release.\n');
  for(let n=0;n<2;n++)execFileSync(process.execPath,['build.mjs'],{cwd:edge});
  const current=JSON.parse(await readFile(manifestPath,'utf8'));
  assert.notEqual(current.current.find(x=>x.startsWith('library.')),oldLibrary);
  assert.deepEqual(await readFile(path.join(edge,'public/web',oldLibrary)),oldBytes);
  assert(!current.current.some(x=>/bench|test/.test(x)));
  const html=await readFile(path.join(edge,'public/index.html'),'utf8');
  for(const match of html.matchAll(/(?:src|href)="(\/web\/[^\"]+)"/g)){
   assert.match(match[1],/\.[a-f0-9]{12}\./);assert(await readFile(path.join(edge,'public',match[1])));
  }
 }finally{await rm(dir,{recursive:true,force:true});}
});

test('backend requests carry the Modal proxy key, and fail closed without it',async()=>{
 const sent=[],realFetch=globalThis.fetch;
 globalThis.fetch=async(url,init)=>{sent.push(init.headers);return new Response('[]');};
 try{
  const env={DB,MYDJ_KEY:'test-key',MODAL_ORIGIN:'https://backend.test',MODAL_KEY:'wk-test',MODAL_SECRET:'ws-test'};
  const forged={Cookie:cookie,'Modal-Key':'wk-forged','Modal-Secret':'ws-forged'};
  assert.equal((await worker.fetch(new Request('https://dj.test/api/tracks',{headers:forged}),env)).status,200);
  assert.equal(sent[0].get('Modal-Key'),'wk-test');assert.equal(sent[0].get('Modal-Secret'),'ws-test');
  const missing=await worker.fetch(new Request('https://dj.test/api/tracks',{headers:{Cookie:cookie}}),{...env,MODAL_SECRET:''});
  assert.equal(missing.status,503);assert.equal(sent.length,1,'no request leaves without the key');
 }finally{globalThis.fetch=realFetch;}
});
