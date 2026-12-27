// Exercise both separate Wrangler bundles against a shared local D1 with a
// synthetic clock for the initial coverage and an isolated upstream fixture.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {resolve} from 'node:path';
import {Miniflare,Response,convertV4MiniflareOptions} from 'miniflare';
import {localDb} from '../tests/support/local-db.mjs';
import {openGroup} from '../lib/patch.js';
const local=localDb('.compiled/base.sql');
const base=local.prepare("SELECT * FROM status_patch ORDER BY slot").all().results;
const data=atob(base[0].payload),id=data.slice(1,data.indexOf('\0'));
const first=openGroup(base[0].payload).station(id).chargers[0];
const code=first.status==='2'?'3':'2';
if(Date.now()%60000>55000)await new Promise(resolve=>setTimeout(resolve,5100));
const now=Date.now(),stamp=new Date(now+32400000-1000).toISOString().slice(0,19).replace(/\D/g,'');
const schema=readFileSync('migrations/0001_status.sql','utf8').split(';').filter(x=>x.trim());
function bundle(dir,name){
  const path=resolve(dir,name);
  const bins=[...readFileSync(path,'utf8').matchAll(/from "\.\/([\w-]+\.bin)"/g)];
  return {name,compatibilityDate:'2026-10-01',modulesRoot:resolve(dir),
    modules:[{type:'ESModule',path},...bins.map(([,file])=>({type:'Data',path:resolve(dir,file)}))],
    d1Databases:{EV_DB:'local-ev-status'}};
}
let calls=0;
const mf=new Miniflare(convertV4MiniflareOptions({cf:false,workers:[
  {...bundle('dist','index.js'),bindings:{EV_GROUP_READS:'true'},outboundService:()=>new Response('',{status:403})},
  {...bundle('dist/collector','collector.js'),bindings:{EV_MINUTE_ENABLED:'true',EV_STATUS_DAY_BUDGET:'1440',DATA_GO_KR_SERVICE_KEY:'test-only'},
    outboundService:async req=>{
      const url=new URL(req.url);
      assert.equal(url.pathname,'/B552584/EvCharger/getChargerStatus');calls++;
      return Response.json({resultCode:'00',pageNo:1,totalCount:1,items:{item:[{statId:id,chgerId:first.id,stat:code,statUpdDt:stamp}]}});
    }}
]}));
try{
  const db=await mf.getD1Database('EV_DB','index.js');
  for(const stmt of schema)await db.prepare(stmt).run();
  for(const row of base)await db.prepare("INSERT INTO status_patch(slot,kind,generation,seq,coverage,payload) VALUES(?,'BASE',?,0,?,?)")
    .bind(row.slot,row.generation,Math.floor(now/1000)-60,row.payload).run();
  const collector=await mf.getWorker('collector.js');
  async function read(){
    const res=await mf.dispatchFetch('https://test.invalid/api/status/batch?ids='+id,{headers:{Origin:'https://ev.softm.net'}});
    const result=await res.json();
    assert.equal(res.status,200,JSON.stringify(result));
    return result;
  }
  assert.equal((await read()).stations[0].chargers[0].status,first.status);
  const at=Date.now();
  for(let i=0;i<2;i++){
    const run=await collector.scheduled({scheduledTime:at,cron:'* * * * *'});
    assert.equal(run.outcome,'ok');
  }
  assert.equal((await db.prepare('SELECT result FROM collection_minute').first()).result,'ok');
  assert.equal(calls,1);
  const after=await read();
  assert.equal(after.seq,1);
  assert.equal(after.stations[0].chargers[0].status,code);
  console.log('Local D1 passed: 32 groups, two workerd bundles, duplicate cron suppressed, new seq visible');
}finally{await mf.dispose()}
