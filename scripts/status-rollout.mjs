// One release, one collector. Only the explicitly selected command has side effects.
import {readFileSync,writeFileSync} from 'node:fs';
import assert from 'node:assert/strict';
import {setTimeout as wait} from 'node:timers/promises';
import {gunzipSync} from 'node:zlib';
import {connect,seed,cli,dbName} from './cloud.mjs';
import {checkTransition,verifyReceipts} from './gate.mjs';
const command=process.argv[2],env=process.env;
assert(['dry','activate','observe','stop'].includes(command));
const json=file=>JSON.parse(readFileSync(file,'utf8'));
const root='https://evchargingstation-status.softm.workers.dev/api/';
const get=async path=>{
  const r=await fetch(root+path,{headers:{Origin:'https://ev.softm.net'},redirect:'error',signal:AbortSignal.timeout(18000)});
  assert(r.ok,'Reader HTTP '+r.status);return r.json();
};
const dry=command==='dry';
const activate=command==='activate';
const meta=json('data/station-groups.meta.json');
const generation=meta.release;
assert(/^\d{8}T\d{6}-[a-f0-9]{10}$/.test(generation));
if(activate){
  checkTransition(env);
  verifyReceipts(json('.cache/ev-receipts.json'));
  assert(env.DATA_GO_KR_SERVICE_KEY?.trim(),'Provider key missing');
}
const key=env.DATA_GO_KR_SERVICE_KEY;
delete env.DATA_GO_KR_SERVICE_KEY;
const remote=dry?{uuid:'00000000-0000-0000-0000-000000000000'}:await connect();
const binding='\n[[d1_databases]]\nbinding = "EV_DB"\ndatabase_name = "'+dbName+'"\ndatabase_id = "'+remote.uuid+'"\n';
const render=(name,content)=>{
  const out='.ev-'+name+'.toml';
  writeFileSync(out,content+binding);
  return out;
};
const reader=use=>render('reader',readFileSync('wrangler.toml','utf8')+
  '\n[vars]\nEV_GROUP_READS = "'+String(use)+'"\nEV_GENERATION = "'+generation+'"\n');
const collector=use=>{
  let config=readFileSync('wrangler.collector.toml','utf8');
  if(use)config=config.replace('ENABLED = "false"','ENABLED = "true"')
    .replace('BUDGET = "0"','BUDGET = "'+(dry?1440:checkTransition(env))+'"')
    .replace('crons = []','crons = ["* * * * *"]');
  return render('collector',config);
};
const deploy=config=>cli(['deploy','-c',config,'--keep-vars',...(dry?['--dry-run']:[])]);
async function stop(){
  const cloud=await connect();
  if(cloud.collector){
    await cloud.stop();
    const entries=await cloud.schedules();
    assert.equal((entries.schedules??entries).length,0,'Check collector schedules');
  }
  deploy(reader(false));
  console.log('No minute trigger. Wait for inflight work to drain, then restore the Actions feed.');
}
if(dry){
  deploy(reader(false));deploy(collector(false));deploy(collector(true));deploy(reader(true));
}else if(command==='stop'){
  await stop();
}else if(activate){
  if(remote.collector){
    const current=await remote.schedules();
    assert.equal((current.schedules??current).length,0,'Stop the old schedule before changing releases');
  }
  // Prepare both bundles before any trigger. Existing reader secret remains in place.
  deploy(collector(false));
  cli(['secret','put','DATA_GO_KR_SERVICE_KEY','-c','.ev-collector.toml'],{input:key,stdio:['pipe','ignore','inherit']});
  deploy(reader(false));
  await seed(remote,false);
  try{
    assert(Date.now()/1000-Date.parse(json('.pages/data/manifest.json').statusCoverageAt)/1000<480,'Coverage window closed');
    deploy(collector(true));
    let ok=false;
    for(let i=0;i<18;i++){
      await wait(10000);
      const row=(await remote.query('SELECT generation,result,missed,seq,coverage FROM collection_minute ORDER BY minute DESC LIMIT 1')).results[0];
      if(row?.generation!==generation)continue;
      assert(row.result!=='failed'&&!row.missed,'Change-feed error');
      if(row.result==='ok'&&row.seq>0&&Date.now()/1000-row.coverage<180){ok=true;break}
    }
    assert(ok,'No timely Cron confirmation');
    deploy(reader(true));
    const mapping=JSON.parse(gunzipSync(readFileSync('data/station-groups.json.gz')));
    const ids=new Map();
    for(const [id,g] of Object.entries(mapping))if(!ids.has(g))ids.set(g,id);
    assert.equal(ids.size,32);
    for(const id of ids.values()){
      const r=await get('status/batch?ids='+id);
      assert(r.generation===generation&&r.seq>0&&r.stations.length===1&&r.stations[0].stationId===id);
    }
    assert((await get('health')).minute?.fresh);
    console.log('32 groups verified. Set EV_STATUS_OWNER to cron. Verify web preview before public activation.');
  }catch{
    await stop();
    throw Error('Activation failed. Check the prior snapshot and ledger before restoring Actions.');
  }
}else{
  const health=await get('health');
  const q=await remote.query(`SELECT COUNT(*) AS minutes, SUM(calls) AS calls, SUM(missed) AS unmapped,
    SUM(result='failed') AS failures, MAX(coverage) AS last, MAX(elapsed_ms) AS maxElapsed
    FROM collection_minute WHERE minute>=unixepoch()/60-1439`);
  const bases=await remote.query("SELECT COUNT(*) AS groups,MAX(seq)-MIN(seq) AS lag,COUNT(DISTINCT generation) AS generations FROM status_patch WHERE kind='BASE'");
  const stats=q.results[0],group=bases.results[0];
  console.log(JSON.stringify({checkpoint:env.CHECKPOINT,at:new Date().toISOString(),group,stats,reader:health.groupEnabled,
    fresh:health.minute?.fresh,latest:health.minute?.last,queryReads:q.meta.rows_read+bases.meta.rows_read}));
  assert(group.groups===32&&group.lag<=31&&group.generations===1);
  assert(health.groupEnabled&&health.minute?.fresh&&health.minute.last?.result==='ok'&&!stats.unmapped&&!stats.failures);
}
