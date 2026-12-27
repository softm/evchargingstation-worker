import assert from 'node:assert/strict';
import {readFileSync,writeFileSync,rmSync} from 'node:fs';
import {createHash,randomBytes} from 'node:crypto';
import {gunzipSync} from 'node:zlib';
import {execFileSync,spawn} from 'node:child_process';
import {setTimeout as wait} from 'node:timers/promises';
import {localDb} from '../tests/support/local-db.mjs';
import {openGroup} from '../lib/patch.js';
const local=localDb('.compiled/base.sql');
const map=JSON.parse(gunzipSync(readFileSync('data/station-groups.json.gz')));
const lookup=Array.from({length:32},()=>[]);
for(const [id,g] of Object.entries(map))lookup[g-1].push(id);
const base=local.prepare("SELECT * FROM status_patch ORDER BY slot").all().results;
const picks=base.map(({payload},i)=>{
  const group=openGroup(payload);
  return lookup[i].slice(0,400).map(statId=>({statId,chgerId:group.station(statId).chargers[0].id}));
});
const start=base[0].coverage*1000;
const test=process.argv.includes('--dry');
const name='ev-cpu-'+randomBytes(6).toString('hex');
const key='Bearer '+randomBytes(32).toString('base64url');
const digest=createHash('sha256').update(key).digest('base64');
const guard='.compiled/test-guard.js',conf='.ev-sandbox.toml';
const token=process.env.CLOUDFLARE_API_TOKEN;
const started=Date.now();
let tail;
let prefix='',dbid='',deployed=false;
async function api(path,method='GET',body) {
  const res=await fetch('https://api.cloudflare.com/client/v4/accounts'+prefix+path,{method,redirect:'error',
    headers:{Authorization:'Bearer '+token,'content-type':'application/json'},body:body?JSON.stringify(body):undefined,
    signal:AbortSignal.timeout(25000)});
  const obj=await res.json().catch(()=>({}));
  if(!res.ok||!obj.success)throw Error('Cloud '+method+' '+path.split('/').slice(0,3).join('/')+' '+res.status+' code '+Number(obj.errors?.[0]?.code||0));
  return obj.result;
}
function wrangler(...args){
  const r=execFileSync('node_modules/.bin/wrangler',args,{stdio:['ignore','pipe','pipe'],timeout:110000,encoding:'utf8'});
  if(test)console.log(r.split('\n').filter(l=>l.includes('gzip')));
}
const script='/workers/scripts/'+name;
const safe=s=>/^[-a-z0-9]+$/.test(s);
async function telemetry(){
  const info=await api('/workers/observability/telemetry/query','POST',{
    queryId:name,view:'events',timeframe:{from:started-5000,to:Date.now()},limit:100,
    parameters:{datasets:['cloudflare-workers'],filters:[{key:'$metadata.service',operation:'eq',type:'string',value:name}],filterCombination:'and',limit:100}});
  const events=info.events?.events||[];
  const values=[];
  for(const e of events){
    const w=e.$workers;
    if(!w||w.scriptName!==name||w.outcome===undefined)continue;
    const path=new URL(w.event?.request?.url||e.$metadata?.url||'https://invalid.invalid').pathname;
    if(!/^\/(read|feed)[0-9-]+$/.test(path))continue;
    values.push([path,w.outcome,w.cpuTimeMs??null,w.wallTimeMs??null]);
  }
  console.log('Cloudflare logs',events.length,'samples',JSON.stringify(values));
  return values;
}
async function execute(){
  let domain;
  if(!test){
    assert(token&&process.env.GITHUB_REPOSITORY==='softm/evchargingstation-worker');
    let account=process.env.CLOUDFLARE_ACCOUNT_ID;
    if(!account){
      const accounts=await api('');
      assert.equal(accounts.length,1);
      account=accounts[0].id;
    }
    assert(/^[0-9a-f]{32}$/.test(account));
    prefix='/'+account;
    process.env.CLOUDFLARE_ACCOUNT_ID=account;
    assert(!(await api('/workers/scripts')).some(s=>s.id===name));
    const dbs=await api('/d1/database');
    assert(dbs.length<10&&!dbs.some(x=>x.name===name),'No free sandbox database slot');
    console.log('Test worker',name);
    const db=await api('/d1/database','POST',{name});
    assert(db.name===name&&/^[a-f0-9-]{36}$/.test(db.uuid));
    dbid=db.uuid;
    console.log('New isolated database allocated');
  }
  writeFileSync(guard,'export const digest='+JSON.stringify(digest)+',expires='+(Date.now()+600000)+';');
  writeFileSync(conf,[
    'name = "'+name+'"','main = "bench/edge.js"','compatibility_date = "2026-10-01"','workers_dev = true','preview_urls = false',
    '[observability.logs]','enabled = true','head_sampling_rate = 1','invocation_logs = true',
    '[[rules]]','type = "Data"','globs = ["**/*.bin"]','fallthrough = true',
    '[[d1_databases]]','binding = "EV_DB"','database_name = "'+name+'"','database_id = "'+(dbid||'00000000-0000-0000-0000-000000000000')+'"'
  ].join('\n')+'\n');
  if(test){wrangler('deploy','--dry-run','-c',conf);return}
  wrangler('d1','execute',name,'-c',conf,'--remote','--file=.compiled/base.sql','--yes');
  console.log('Isolated D1 seeded');
  deployed=true;
  wrangler('deploy','-c',conf);
  domain='https://'+name+'.softm.workers.dev';
  console.log('Isolated worker deployed');
  const invoke=async (path,time,body='')=>{
    for(let retry=0;retry<=4;retry++){
    const r=await fetch(domain+'/'+path+'?time='+time,{method:'POST',body,headers:{Authorization:key},
      redirect:'error',signal:AbortSignal.timeout(30000)});
    const j=await r.json().catch(()=>({}));
    console.log(path,r.status,j.code||'',j.seq,j.changes||j.stations?.length);
    if(r.status===404&&retry<4){await wait(2000);continue}
    return j;
    }
  };
  tail=spawn('node_modules/.bin/wrangler',['tail',name,'--format','json','-c',conf],{stdio:['ignore','pipe','pipe']});
  // Report only timing fields for this disposable Worker. Never print event bodies.
  tail.stderr.resume();
  let buffer='';
  tail.stdout.on('data',chunk=>{
    buffer+=chunk.toString();
    if(buffer.length>150000)buffer='';
    for(;;){
      const match=/^\}/m.exec(buffer);
      if(!match)break;
      const json=buffer.slice(buffer.indexOf('{'),match.index+1);
      buffer=buffer.slice(match.index+1);
      try{
        const x=JSON.parse(json);
        const u=x.event?.request?.url;
        const path=u?new URL(u).pathname:'rpc';
        if(path==='rpc'||/^\/(feed|read)[-0-9]+$/.test(path))console.log('CPU sample',path,x.outcome,x.cpuTime??x.cpuTimeMs??'not included',x.wallTime??'');
      }catch{}
    }
  });
  await wait(30000);
  let ready=false;
  for(let n=0;n<10&&!ready;n++){
    await wait(2500);
    ready=!!(await invoke('ready',start).catch(()=>({}))).ok;
  }
  assert(ready,'Worker unavailable');
  let seq=0,clock=start,requests=0,invalidReads=0;
  async function feed(count){
    const time=clock+60000;
    const stamp=new Date(time+32400000-1000).toISOString().slice(0,19).replace(/\D/g,'');
    const changes=picks.flatMap(list=>list.slice(0,count/32)).map((c,i)=>({...c,stat:(i+seq)%2?'2':'3',statUpdDt:stamp}));
    const pages=[];
    for(let i=0;i<count;i+=1024)pages.push(JSON.stringify({resultCode:'00',totalCount:count,pageNo:pages.length+1,items:{item:changes.slice(i,i+1024)}}));
    const result=await invoke('feed-'+count+'-'+(++requests),time,pages.join('\n'));
    await wait(1100);
    clock=time;
    if(result.seq===seq+1&&result.changes===count)seq++;
  }
  async function read(width){
    const ids=lookup.slice(0,width).flatMap(arr=>arr.slice(0,96/width));
    const r=await invoke('read-'+width+'-'+(++requests),clock,JSON.stringify(ids));
    if(r.stations?.length!==96||r.seq!==seq)invalidReads++;
  }
  await read(1);await read(8);
  for(const n of [128,128,512,1024,2048,4096,12800,12800]){
    await feed(n);
    if([128,2048,12800].includes(n))await read(n===128?1:8);
  }
  let samples=[];
  for(let i=0;i<5;i++){
    await wait(16000);
    try{samples=await telemetry()}catch(e){console.log(e.message);break}
    if(samples.length>=requests)break;
  }
  const complete=samples.length===requests&&samples.every(([,out,cpu])=>out==='ok'&&Number.isFinite(cpu));
  console.log('Expected requests',requests,'collector commits',seq,'observed',samples.length,'complete',complete);
  if(!complete)console.log('::warning::Check invocation logs, including RPCs, in the Cloudflare dashboard before activation');
  if(seq!==8||invalidReads||samples.some(x=>x[2]>10))throw Error('CPU or completeness check did not pass');
}
async function clean(){
  tail?.kill();
  if(test)return;
  assert(safe(name)&&/^ev-cpu-[a-f0-9]{12}$/.test(name));
  if(deployed&&(await api('/workers/scripts')).some(s=>s.id===name)){
    await api(script,'DELETE');console.log('Removed isolated worker');
  }
  if(dbid){
    const x=await api('/d1/database/'+dbid);
    assert(x.name===name&&x.uuid===dbid);
    await api('/d1/database/'+dbid,'DELETE');
    console.log('Removed isolated database');
  }
}
try{await execute()}catch(e){
  console.error('Test failed',e.status?'Wrangler exit '+e.status+' code '+String(e.stdout||'').match(/code: [0-9]+/)?.[0]:e.message.slice(0,125));
  process.exitCode=1;
}finally{
  try{await clean()}finally{rmSync(guard,{force:true});rmSync(conf,{force:true})}
}
