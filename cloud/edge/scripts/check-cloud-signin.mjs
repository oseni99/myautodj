import assert from 'node:assert/strict';
import {writeFile} from 'node:fs/promises';
const origin=process.argv[2],output=process.argv[3];
const url=new URL(origin);
assert(url.protocol==='https:'&&/^mydj-auth-cpu-check-[a-z0-9-]+\.[a-z0-9-]+\.workers\.dev$/.test(url.hostname),'Only the isolated CPU-check Worker is allowed.');
const results=[],password='synthetic-cpu-check-password',invite='isolated-cpu-check-invite-20261103';
let cookie='',sequence=0;
async function request(path,method='GET',body,expected=200){
 const started=performance.now(),label=`check${sequence++}`,headers={Origin:origin,...(cookie?{Cookie:cookie}:{}),...(body?{'Content-Type':'application/json'}:{})};
 const response=await fetch(origin+path+'?case='+label,{method,headers,body:body?JSON.stringify(body):undefined,signal:AbortSignal.timeout(15000)});
 const data=await response.json();
 results.push({label,path,status:response.status,expected,client_ms:performance.now()-started,ray:response.headers.get('cf-ray')});
 assert.equal(response.status,expected,JSON.stringify({path,status:response.status,data}));
 if(expected===200&&(path==='/api/login'||path==='/api/signup')){
  assert.equal(data.name,body.name);
  cookie=response.headers.getSetCookie().map(value=>value.split(';')[0]).join('; ');
  assert.match(cookie,/mydj_session=[a-f0-9]{64}/);
 }
 return data;
}
try{
 await request('/api/signup','POST',{name:'cloud_cpu_0',password,invite});
 assert.equal((await request('/api/me')).name,'cloud_cpu_0');
 for(let round=0;round<5;round++){
  await request('/api/signup','POST',{name:`cloud_cpu_${round+1}`,password,invite});
  for(let i=0;i<10;i++){
   if(i%2===0){await request('/api/login','POST',{name:'cloud_cpu_0',password});await request('/api/login','POST',{name:'cloud_cpu_0',password:'wrong-password'},401);}
   else{await request('/api/login','POST',{name:'cloud_cpu_0',password:'wrong-password'},401);await request('/api/login','POST',{name:'cloud_cpu_0',password});}
  }
 }
 await request('/api/signup','POST',{name:'cloud_cpu_0',password,invite},409);
 await request('/api/logout','POST');
 await request('/api/me','GET',undefined,401);
 console.log(JSON.stringify({passed:results.length,failures:0,first_signup_client_ms:results[0].client_ms,origin}));
}finally{
 if(output)await writeFile(output,JSON.stringify({origin,started_at:new Date(Date.now()-results.reduce((s,r)=>s+r.client_ms,0)).toISOString(),results},null,2)+'\n');
}
