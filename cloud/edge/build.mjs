import {readFile,writeFile,mkdir,readdir,rm} from 'node:fs/promises';
import {createHash} from 'node:crypto';
import {fileURLToPath} from 'node:url';
import path from 'node:path';
const root=path.dirname(fileURLToPath(import.meta.url)),web=path.resolve(root,'../../web'),out=path.join(root,'public');
const files=['app.css','library.js','names.js','order.js','mix.js','beats.js','icon-512.png','apple-touch-icon.png'];
await mkdir(path.join(out,'web'),{recursive:true});
let previous={current:[]};
try{previous=JSON.parse(await readFile(path.join(out,'manifest.json'),'utf8'));}catch(error){if(error.code!=='ENOENT')throw error;}
const names=new Map();
for(const name of files){
 const bytes=await readFile(path.join(web,name));const ext=path.extname(name),base=path.basename(name,ext);
 const hashed=`${base}.${createHash('sha256').update(bytes).digest('hex').slice(0,12)}${ext}`;
 names.set(`/web/${name}`,`/web/${hashed}`);await writeFile(path.join(out,'web',hashed),bytes);
 if(name.endsWith('.png'))await writeFile(path.join(out,'web',name),bytes);
}
for(const name of ['index.html','login.html','jam.html']){
 let html=await readFile(path.join(web,name),'utf8');
 html=html.replace(/(src|href)="(\/web\/[^"?]+)(?:\?[^\"]*)?"/g,(match,attr,url)=>{
  if(!names.has(url))throw new Error(`Unlisted asset ${url} in ${name}`);
  return `${attr}="${names.get(url)}"`;
 });
 await writeFile(path.join(out,name),html);
}
const current=[...names.values()].map(x=>x.slice('/web/'.length));
const prior=JSON.stringify(current)===JSON.stringify(previous.current)?previous.previous||[]:previous.current;
const keep=new Set([...current,...prior,'icon-512.png','apple-touch-icon.png']);
for(const name of await readdir(path.join(out,'web')))if(!keep.has(name))await rm(path.join(out,'web',name));
await writeFile(path.join(out,'manifest.json'),JSON.stringify({current,previous:prior},null,2)+'\n');
console.log(`Built three pages and ${files.length} versioned public assets. Bench and tests excluded.`);
