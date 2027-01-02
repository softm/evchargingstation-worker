import {test} from 'node:test';
import assert from 'node:assert/strict';
import {gzipSync} from 'node:zlib';
import {createHash} from 'node:crypto';
import {verifyPages} from '../scripts/verify-pages.mjs';
import {registryPath,manifestSlots} from '../lib/registry-release.js';
const release='20270101T231118-123456789a';
const region={code:'11',path:'releases/'+release+'/regions/11.json.gz'};
const manifest={schemaVersion:1,mode:'snapshot',registryRelease:release,totalStations:1,
  generatedAt:'2027-01-01T23:11:18Z',statusCoverageAt:'2027-01-01T23:10:14Z',
  regions:[region],searchIndex:{path:'search/stations.json.gz'}};
const old={...manifest,generatedAt:'2027-01-01T23:02:53Z',statusCoverageAt:'2027-01-01T23:02:03Z'};
const bytes=o=>Buffer.from(JSON.stringify(o));
const records=(time,id='A')=>({schemaVersion:1,stations:{[id]:['11','SE',time,[['01','2',time]]]}});
const prior=bytes(records(old.statusCoverageAt));
const hash=b=>createHash('sha256').update(b).digest('hex');
function replay(change){
  const start=Date.parse('2027-01-01T23:13:06Z');
  let now=start;
  const log=[], expired=[],calls=[];
  const file=p=>p==='manifest.json'?bytes(manifest):p.startsWith('status-v1/')?
    bytes(records(manifest.statusCoverageAt)):Buffer.from(p);
  const args={now:()=>now, sleep:async ms=>{now+=ms;},budgetMs:16000,
    staleUntil:start+15000,previous:{published:true,outcome:'success',coverage:old.statusCoverageAt,
      registrySha256:{'status-v1/00.json':hash(prior)}},
    read:async p=>file(p),warn:(...a)=>log.push(a.join(' ')),
    onExpiredPublic:(age,path)=>expired.push([path,age]),
    request:async url=>{
      const p=new URL(url).pathname.split('/data/')[1];calls.push(p);
      const data=change(p,calls)??(p.startsWith('manifest-')?bytes(manifest):
        p.includes('/status-v1/')?gzipSync(file('status-v1/00.json')):file(p));
      return data instanceof Response?data:new Response(data,{headers:{'access-control-allow-origin':'*'}});
    }};
  return {args,log,calls,expired,elapsed:()=>now-start};
}

test('1309: recover only the exact previous shard through a verified immutable copy',async()=>{
  const t=replay(p=>p==='status-v1/00.json'?prior:null);
  assert.equal(await verifyPages(t.args),manifest.generatedAt);
  assert.ok(t.calls.includes(registryPath(manifest,'00')));
  assert.equal(t.expired[0][0],'status-v1/00.json');
  assert.equal(t.elapsed(),0);
});
test('1483: stale canonical manifest, exact rotating copy before and after children',async()=>{
  const t=replay(p=>p==='manifest.json'?bytes(old):null);
  assert.equal(await verifyPages(t.args),manifest.generatedAt);
  assert.equal(t.calls.filter(p=>p.startsWith('manifest-')).length,2);
  assert.equal(t.expired[0][1],663000);
  assert.equal(t.elapsed(),0);
});
test('no recovery on corrupt or mixed data, wrong bytes, expired replacement, CORS failure or rollback',async()=>{
  for(const mode of ['corrupt','hash','wrong','gzip','cors','expired','rollback','both-stale']){
    const t=replay((p,calls)=>{
      if(mode==='rollback')return p==='manifest.json'&&calls.length>1?bytes(old):null;
      if(mode==='both-stale')return p.startsWith('manifest')?bytes(old):null;
      if(p==='status-v1/00.json')return mode==='corrupt'?'corrupt':prior;
      if(p.includes('/status-v1/'))return mode==='cors'?new Response(gzipSync(bytes(records(manifest.statusCoverageAt)))):
        mode==='wrong'?gzipSync(prior):mode==='gzip'?Buffer.from('bad'):null;
    });
    if(mode==='hash')t.args.previous.registrySha256={};
    if(mode==='expired')t.args.now=()=>Date.parse(manifest.statusCoverageAt)+600000+t.elapsed();
    await assert.rejects(verifyPages(t.args),undefined,mode);
  }
  assert.equal(registryPath({...manifest,registryRelease:'../x'},'00'),null);
  assert.equal(registryPath({...manifest,regions:[region,{...region,path:'another'}]},'00'),null);
  assert.equal(registryPath(manifest,'../00'),null);
  assert.deepEqual(manifestSlots(29*60000),['manifest-29.json','manifest-14.json']);
});
test('second slot is pinned and rechecked, a rollback there never passes',async()=>{
  for(const rollback of [false,true]){
    const [first,second]=manifestSlots(Date.parse('2027-01-01T23:13:06Z'));
    const t=replay((p,calls)=>p==='manifest.json'||p===first||
      (rollback&&p===second&&calls.filter(x=>x===p).length>1)?bytes(old):null);
    if(rollback) await assert.rejects(verifyPages(t.args));
    else assert.equal(await verifyPages(t.args),manifest.generatedAt);
    assert.ok(t.calls.filter(p=>p===second).length>=2);
  }
});
test('no extra requests on healthy paths',async()=>{
  const t=replay(()=>null);
  await verifyPages(t.args);
  assert.equal(t.calls.length,8);
  assert.equal(t.log.length,0);
});
