import assert from 'node:assert/strict';
import {spawn} from 'node:child_process';
import {randomBytes} from 'node:crypto';
import {mkdtemp,writeFile,readFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import {fileURLToPath} from 'node:url';
import path from 'node:path';
import net from 'node:net';
const root=path.resolve(path.dirname(fileURLToPath(import.meta.url)),'..'),repo=path.resolve(root,'../..');
const dir=await mkdtemp(path.join(tmpdir(),'mydj-edge-test-')),processes=[];
async function port(){const s=net.createServer();await new Promise(r=>s.listen(0,'127.0.0.1',r));const p=s.address().port;await new Promise(r=>s.close(r));return p;}
function start(cmd,args,options={}){const p=spawn(cmd,args,{cwd:root,stdio:['ignore','pipe','pipe'],...options});let log='';p.stdout.on('data',b=>log+=b);p.stderr.on('data',b=>log+=b);p.on('error',e=>log+=e.message);p.output=()=>log;processes.push(p);return p;}
async function run(cmd,args){const p=start(cmd,args);await new Promise((resolve,reject)=>{p.on('error',reject);p.on('exit',code=>code===0?resolve():reject(new Error(p.output())));});}
async function stop(p){const done=new Promise(resolve=>p.once('exit',resolve));p.kill('SIGTERM');await done;}
async function until(fn){for(let i=0;i<150;i++){try{if(await fn())return;}catch{}await new Promise(r=>setTimeout(r,100));}throw new Error('Local service did not become ready.');}
const edgePort=await port(),backendPort=await port(),origin=`http://127.0.0.1:${edgePort}`;
const key=randomBytes(32).toString('hex'),library=path.join(dir,'library');
const config=path.join(dir,'wrangler.json'),persist=path.join(dir,'d1'),wrangler=path.join(root,'node_modules/.bin/wrangler');
await writeFile(config,JSON.stringify({name:'mydj-local-integration',main:path.join(root,'worker.js'),compatibility_date:'2026-11-03',compatibility_flags:['nodejs_compat'],assets:{directory:path.join(root,'public'),binding:'ASSETS',run_worker_first:true,html_handling:'none'},d1_databases:[{binding:'DB',database_name:'mydj-auth',database_id:'00000000-0000-0000-0000-000000000000'}],ratelimits:[{name:'AUTH_LIMITER',namespace_id:'9101',simple:{limit:100,period:60}},{name:'WAKE_LIMITER',namespace_id:'9102',simple:{limit:100,period:60}}],vars:{MODAL_ORIGIN:`http://127.0.0.1:${backendPort}`,LOCAL_TEST:'true',SIGNUPS_ENABLED:'true',MYDJ_ADMINS:'exampleadmin'}}));
await writeFile(path.join(dir,'.dev.vars'),`MYDJ_KEY="${key}"\nMYDJ_INVITE="test-invite"\n`,{mode:0o600});
const name='fresh_user';
let cookie='';
const req=(url,method='GET',body,extra={})=>fetch(origin+url,{method,redirect:'manual',headers:{Origin:origin,...(cookie?{Cookie:cookie}:{}),...(body?{'Content-Type':'application/json'}:{}),...extra},...(body?{body:JSON.stringify(body)}:{})});
function backend(){return start(path.join(repo,'helper/.venv/bin/uvicorn'),['server:app','--app-dir',path.join(repo,'helper'),'--host','127.0.0.1','--port',String(backendPort)],{env:{...process.env,MYDJ_DATA:library,R2_BUCKET:'',MYDJ_KEY:key,MYDJ_EDGE_AUTH:'1',MYDJ_ADMINS:''}});}
try{
 await run(process.execPath,['build.mjs']);
 await run(wrangler,['d1','execute','mydj-auth','--local','--config',config,'--persist-to',persist,'--file',path.join(root,'schema.sql')]);
 const worker=start(wrangler,['dev','--local','--config',config,'--persist-to',persist,'--ip','127.0.0.1','--port',String(edgePort),'--show-interactive-dev-session=false']);
 await until(async()=>{if(worker.exitCode!==null)throw new Error(worker.output());return (await req('/login')).status===200;});
 assert.equal((await req('/')).status,303);assert.equal((await req('/web/bench.html')).status,404);
 assert.equal((await req('/api/login','POST',{name,password:'secret1'},{Origin:'https://evil.invalid'})).status,403);
 assert.equal((await req('/api/signup','POST',{name,password:'secret1',invite:'wrong'})).status,403);
 assert.equal((await req('/api/signup','POST',{name:' ExampleAdmin ',password:'secret1',invite:'test-invite'})).status,409,'configured admin names cannot be claimed through signup');
 const signup=await req('/api/signup','POST',{name,password:'secret1',invite:'test-invite'});assert.equal(signup.status,200,await signup.clone().text());
 cookie=signup.headers.getSetCookie().map(x=>x.split(';')[0]).join('; ');
 assert.match(cookie,/mydj_session=[a-f0-9]{64}/);
 assert.deepEqual(await (await req('/api/me')).json(),{name,admin:false});
 assert.equal((await req('/')).status,200);
 assert.equal((await req('/web/icon-512.png')).status,200);
 assert.equal((await req('/api/tracks')).status,503,'only the library waits for Modal');
 await run(wrangler,['d1','execute','mydj-auth','--local','--config',config,'--persist-to',persist,'--command','UPDATE sessions SET expires=0']);
 assert.equal((await req('/api/me')).status,401,'expired D1 sessions must not authenticate');
 assert.equal((await req('/api/login','POST',{name,password:'wrong-password'})).status,401);
 const login=await req('/api/login','POST',{name,password:'secret1'});assert.equal(login.status,200);
 cookie=login.headers.getSetCookie().map(x=>x.split(';')[0]).join('; ');
 const duplicates=await Promise.all([req('/api/signup','POST',{name:'another_user',password:'secret1',invite:'test-invite'}),req('/api/signup','POST',{name:'another_user',password:'secret1',invite:'test-invite'})]);
 assert.deepEqual(duplicates.map(r=>r.status).sort(),[200,409]);
 console.log('Verified fresh signup, login, session and app with Modal unavailable; concurrent duplicate signup refused.');
 let app=backend();
 await until(async()=>{if(app.exitCode!==null)throw new Error(app.output());return (await req('/api/wake','POST')).status===200;});
 const tracks=await req('/api/tracks');assert.deepEqual(await tracks.json(),[]);assert.equal(tracks.headers.get('X-Mydj-User'),name);
 assert.equal((await req('/api/tracks','GET',undefined,{'X-Mydj-Account':'old-account'})).status,409);
 assert.equal((await fetch(`http://127.0.0.1:${backendPort}/api/tracks`,{headers:{'X-Mydj-Identity':'forged'}})).status,401);
 const state=JSON.parse(await readFile(path.join(library,'users.json'),'utf8'));assert.deepEqual(state,{[name]:{songs:[]}},'membership stores no passwords and starts empty');
 assert.equal((await req('/api/library/start','POST')).status,200);
 assert.equal((await fetch(`http://127.0.0.1:${backendPort}/api/tracks`,{headers:{Cookie:'mydj_user=old-account.fake'}})).status,401);
 console.log('Verified signed backend identity, account binding and empty idempotent ownership without credentials.');
 await stop(app);
 assert.equal((await req('/login')).status,200);assert.equal((await req('/')).status,200);assert.equal((await req('/api/me')).status,200);
 assert.equal((await req('/api/tracks')).status,503);
 const logout=await req('/api/logout','POST');assert.equal(logout.status,200);assert.equal(logout.headers.getSetCookie().length,3);
 assert.equal((await req('/api/me')).status,401,'logout revokes even a copied token');
 cookie='';assert.equal((await req('/api/me')).status,401);
 console.log('Verified returning session and static app with Modal unavailable, clean library failure and local logout.');
 app=backend();
 await until(async()=>(await req('/api/wake','POST')).status===200);
 const again=await req('/api/login','POST',{name,password:'secret1'});assert.equal(again.status,200);
 cookie=again.headers.getSetCookie().map(x=>x.split(';')[0]).join('; ');
 assert.deepEqual(await (await req('/api/tracks')).json(),[]);
 console.log('Verified library recovery after backend restart. Cloudflare D1 handles authentication; no account conversion or external auth provider.');
 if(process.argv.includes('--preview')){
  console.log(`Local preview ${origin}/login. Synthetic username ${name}, password secret1.`);
  await new Promise(resolve=>{process.once('SIGINT',resolve);process.once('SIGTERM',resolve);});
 }
}catch(error){for(const p of processes)if(p.exitCode!==null&&p.exitCode!==0)console.error(p.output());throw error;}
finally{for(const p of processes.reverse())if(p.exitCode===null)p.kill('SIGTERM');}
