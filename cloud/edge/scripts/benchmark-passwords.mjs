import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {writeFile} from 'node:fs/promises';
import {cpus,loadavg} from 'node:os';
import {fileURLToPath} from 'node:url';
import {Miniflare,convertV4MiniflareOptions} from '../node_modules/miniflare/dist/src/index.js';
import {SCRYPT} from '../password.js';

// Local workerd CPU is screening evidence; only a deployed request can prove Cloudflare's free limit.
const claim = 'Compare CPU per completed password verification in local workerd, not Cloudflare billing CPU.';
const rounds = 5, batch = 200, costs = [16384,2048,1024,512,256];
const password = 'synthetic-password-only', salt = '00112233445566778899aabbccddeeff';
const expected = JSON.parse(execFileSync(fileURLToPath(new URL('../../../helper/.venv/bin/python',import.meta.url)),['-c',
 `import hashlib,json; print(json.dumps({n:hashlib.scrypt(b"${password}",salt=bytes.fromhex("${salt}"),n=n,r=8,p=1,dklen=64).hex() for n in [${costs}]}))`],{encoding:'utf8'}));
const runtime = new Miniflare(convertV4MiniflareOptions({host:'127.0.0.1',port:0,inspectorPort:0,workers:[{name:'password-benchmark',modules:true,compatibilityDate:'2026-11-03',compatibilityFlags:['nodejs_compat'],script:`
import {scryptSync,timingSafeEqual} from 'node:crypto';
export default {async fetch(request){
 const {n,password,salt,expected}=await request.json();
 if(n===0)return Response.json({matches:true});
 const hash=scryptSync(password,Buffer.from(salt,'hex'),64,{...${JSON.stringify(SCRYPT)},N:n});
 return Response.json({matches:timingSafeEqual(hash,Buffer.from(expected,'hex'))});
}};`}]}));
function processes(){return execFileSync('ps',['-axo','pid=,ppid=,comm='],{encoding:'utf8'}).trim().split('\n').map(line=>{const [,pid,ppid,cmd]=line.match(/^\s*(\d+)\s+(\d+)\s+(.*)$/);return {pid:+pid,ppid:+ppid,cmd};});}
function cpu(pid){const value=execFileSync('ps',['-p',String(pid),'-o','time='],{encoding:'utf8'}).trim();const parts=value.split(':').map(Number);return parts.reduce((s,x)=>s*60+x,0)*1000;}
const request=n=>runtime.dispatchFetch('http://localhost/verify',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({n,password,salt,expected:expected[n]})});
let count=0;
async function check(n,correct=true){
 const response=correct?await request(n):await runtime.dispatchFetch('http://localhost/verify',{method:'POST',body:JSON.stringify({n,password:'wrong-synthetic-password',salt,expected:expected[n]})});
 assert.equal(response.status,200);assert.equal((await response.json()).matches,correct);count++;
}
const measurements=Object.fromEntries([0,...costs].map(n=>[n,[]]));
const metadata={claim,selected_scrypt:SCRYPT,platform:process.platform,arch:process.arch,cores:cpus().length,load:loadavg(),rounds,batch};
try{
 await runtime.ready;
 const pid=processes().find(p=>p.ppid===process.pid&&p.cmd.endsWith('/workerd'))?.pid;
 assert(pid,'The measured process must be this benchmark’s workerd child.');
 for(const n of costs){await check(n);await check(n,false);}
 for(let round=0;round<rounds;round++){
  const order=round%2?[...costs].reverse():costs;
  for(const n of [0,...order]){
   const before=cpu(pid),start=performance.now();
   for(let i=0;i<batch;i++)await check(n);
   measurements[n].push({cpu_ms:(cpu(pid)-before)/batch,wall_ms:(performance.now()-start)/batch});
  }
 }
 const inspector=await runtime.getInspectorURL();
 inspector.protocol='http:';
 const targets=await (await fetch(new URL('/json/list',inspector))).json();
 const target=targets.find(t=>t.webSocketDebuggerUrl);
 assert(target,'Profiler target must exist.');
 const socket=new WebSocket(target.webSocketDebuggerUrl);
 await new Promise((resolve,reject)=>{socket.addEventListener('open',resolve,{once:true});socket.addEventListener('error',reject,{once:true});});
 let id=0;const pending=new Map();
 socket.addEventListener('message',e=>{const message=JSON.parse(e.data);const p=pending.get(message.id);if(p){pending.delete(message.id);message.error?p.reject(new Error(JSON.stringify(message.error))):p.resolve(message.result);}});
 const cdp=(method,params={})=>new Promise((resolve,reject)=>{const next=++id;pending.set(next,{resolve,reject});socket.send(JSON.stringify({id:next,method,params}));});
 await cdp('Profiler.enable');await cdp('Profiler.start');
 for(let i=0;i<10;i++)await check(16384);
 const {profile}=await cdp('Profiler.stop');socket.close();
 const hot=profile.nodes.filter(n=>n.hitCount).sort((a,b)=>b.hitCount-a.hitCount).slice(0,8).map(n=>({function:n.callFrame.functionName,hits:n.hitCount}));
 const median=values=>[...values].sort((a,b)=>a-b)[Math.floor(values.length/2)];
 const summary=Object.fromEntries(Object.entries(measurements).map(([n,rows])=>[n,{cpu_median_ms:median(rows.map(x=>x.cpu_ms)),cpu_range_ms:[Math.min(...rows.map(x=>x.cpu_ms)),Math.max(...rows.map(x=>x.cpu_ms))],wall_median_ms:median(rows.map(x=>x.wall_ms))}]));
 const result={metadata,completed_checks:count,failures:0,summary,measurements,profile_hot:hot,limitation:'CPU counter precision is 10ms per batch. Local hardware and process CPU are not Cloudflare billing CPU; no deployed free-tier claim.'};
 if(process.argv[2])await writeFile(process.argv[2],JSON.stringify(result,null,2)+'\n');
 console.log(JSON.stringify(result,null,2));
}finally{await runtime.dispose();}
