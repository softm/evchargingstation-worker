// The only database this project manages. Do not print tokens or API bodies.
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {readFileSync,writeFileSync} from 'node:fs';
import {DatabaseSync} from 'node:sqlite';

export const dbName='evchargingstation-status-db';
export const statusName='evchargingstation-status';
export const collectorName='evchargingstation-collector';
export const cli=(args,options={})=>execFileSync('node_modules/.bin/wrangler',args,{
  stdio:['ignore','inherit','inherit'],timeout:240000,...options
});
export async function connect(){
  const token=process.env.CLOUDFLARE_API_TOKEN;
  assert(token,'Missing Cloudflare token');
  const api=async (path,kind,body,method)=>{
    const r=await fetch('https://api.cloudflare.com/client/v4/accounts'+path,{
      method:method||(body?'POST':'GET'),headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},
      body:body&&JSON.stringify(body),redirect:'error',signal:AbortSignal.timeout(30000)});
    const j=await r.json().catch(()=>null);
    if(!r.ok||!j?.success)throw Error(kind+' HTTP '+r.status+' code '+Number(j?.errors?.[0]?.code||0));
    return j.result;
  };
  let account=process.env.CLOUDFLARE_ACCOUNT_ID;
  if(!account){
    const list=await api('','Account discovery');
    if(list.length!==1)throw Error('Set CLOUDFLARE_ACCOUNT_ID');
    account=list[0].id;
  }
  assert(/^[a-f0-9]{32}$/.test(account));
  process.env.CLOUDFLARE_ACCOUNT_ID=account;
  const prefix='/'+account;
  const db=(await api(prefix+'/d1/database?name='+dbName,'List D1')).find(x=>x.name===dbName);
  assert(db&&/^[a-f0-9-]{36}$/.test(db.uuid),'Missing EV status database');
  const query=async (sql,params=[])=>{
    const [q]=await api(prefix+'/d1/database/'+db.uuid+'/query','Read EV database',{sql,params});
    assert(q.success);
    return q;
  };
  const scripts=await api(prefix+'/workers/scripts','List scripts');
  assert(scripts.some(x=>x.id===statusName),'Missing status Worker');
  return {query,uuid:db.uuid,collector:scripts.some(x=>x.id===collectorName),
    schedules:async()=>api(prefix+'/workers/scripts/'+collectorName+'/schedules','Collector schedules'),
    stop:async()=>api(prefix+'/workers/scripts/'+collectorName+'/schedules','Disable EV cron',[],'PUT')};
}
export async function seed(remote,initial){
  const file='.compiled/base.sql';
  const sql=readFileSync(file,'utf8');
  const local=new DatabaseSync(':memory:');
  local.exec(sql);
  const rows=local.prepare("SELECT * FROM status_patch WHERE kind='BASE' ORDER BY slot").all();
  assert.equal(rows.length,32);
  const {generation,coverage}=rows[0];
  const info=await remote.query('SELECT COUNT(*) n, MAX(coverage) stamp, (SELECT COUNT(*) FROM collection_minute) minutes FROM status_patch');
  const prior=info.results[0];
  if(initial){
    assert(!remote.collector,'Refusing to bootstrap an account with an existing collector');
    assert.equal(prior.n+prior.minutes,0,'Database is no longer empty');
  }else{
    const age=Date.now()/1000-coverage;
    assert(age>=0&&age<360,'Collect a fresh snapshot before cutover');
    assert(!prior.stamp||prior.stamp<coverage,'Snapshot does not advance existing coverage');
  }
  const published=await fetch('https://softm.github.io/evchargingstation-worker/data/manifest.json?seed='+Date.now(),
    {redirect:'error',signal:AbortSignal.timeout(20000)}).then(r=>r.json());
  assert(published.regions.every(x=>x.path.split('/')[1]===generation)&&published.regions.length===16);
  assert.equal(Math.floor(Date.parse(published.statusCoverageAt)/1000),coverage);
  const guard="INSERT INTO status_patch(slot,kind,generation,seq,coverage) SELECT 0,'BASE','blocked',0,0 WHERE EXISTS(SELECT 1 FROM status_patch) OR EXISTS(SELECT 1 FROM collection_minute);\n";
  writeFileSync('.compiled/import.sql',(initial?guard:'')+sql);
  cli(['d1','execute',dbName,'--remote','--file=.compiled/import.sql','--yes'],{stdio:['ignore','ignore','inherit']});
  let read=0,bytes=0;
  for(const row of rows){
    const {results,meta}=await remote.query("SELECT generation,coverage,seq,payload FROM status_patch WHERE kind='BASE' AND slot=?",[row.slot]);
    const item=results[0];
    assert(item&&item.generation===generation&&item.coverage===coverage&&item.seq===0&&item.payload===row.payload,'BASE mismatch '+row.slot);
    read+=meta.rows_read;bytes+=row.payload.length;
  }
  console.log(JSON.stringify({generation,coverage,verified:rows.length,bytes,rowsRead:read,initial}));
}
