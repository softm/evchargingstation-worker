import {test} from 'node:test';
import assert from 'node:assert/strict';
import {workerHandler} from '../worker.js';
import {shard} from '../lib/shards.js';
import {stationGroups} from '../lib/station-groups.js';
const origin='https://ev.softm.net';
const request=(path,site=origin)=>new Request('https://example.org/api/'+path,{headers:{origin:site}});
const id='SE000014', query='status?stationId='+id+'&region=11';
const stamp=new Date(Date.now()-60000).toISOString();
const stations = {[id]:['11','SE',stamp,[['01','2',null]]]};
const groups = stationGroups(Uint8Array.from([8,...new TextEncoder().encode(id),15]));
function fixture(key){
  const values=new Map();
  const cache={async get(k){return values.get(k)},async set(k,v){values.set(k,v)}};
  let calls=0;
  const handle=workerHandler({DATA_GO_KR_SERVICE_KEY:key},cache,async (url,options)=>{
    assert.equal(options.redirect,'manual');
    if(String(url).endsWith('manifest.json'))return Response.json({schemaVersion:1,mode:'snapshot',totalStations:1});
    if(String(url).endsWith(shard(id)+'.json'))return Response.json({schemaVersion:1,stations});
    assert.equal(url.origin,'https://apis.data.go.kr');
    calls++;
    return Response.json({resultCode:'00',pageNo:1,totalCount:1,items:{item:[{statId:id,chgerId:'01',zcode:'11',busiId:'SE',stat:'3'}]}});
  },groups);
  return {handle,count:()=>calls};
}
test('Worker accepts only the published station and region and reuses the upstream result',async()=>{
 const {handle,count}=fixture('test-only');
 assert.equal((await handle(request(query,'https://other.invalid'))).status,403);
 assert.equal((await handle(request(query+'&region=11'))).status,400);
 assert.equal((await handle(request(query.replace('=11','=22')))).status,404);
 assert.equal(count(),0);
 const response=await handle(request(query));
 assert.equal(response.headers.get('access-control-allow-origin'),origin);
 const live = await response.json();
 assert.equal(live.chargers[0].status,'3');
 assert.equal(live.stationGroup,'g15');
 assert.equal((await (await handle(request(query))).json()).cached,true);
 assert.equal(count(),1);
});
test('unconfigured Worker distinguishes scheduled data and never advances the observation time',async()=>{
 const {handle,count}=fixture('');
 assert.equal((await (await handle(request('health'))).json()).ready,false);
 const data=await (await handle(request(query))).json();
 assert.equal(data.scheduled,true);assert.equal(data.observedAt,stamp);
 assert.equal(data.stationGroup,'g15');
 assert.equal(data.chargers[0].observedAt,stamp);
 assert.equal(count(),0);
});

test('status-v1: the published file name is independent of the 32 groups',()=>{
 assert.equal(shard('SE000014'),'f5');
 assert.equal(shard('ME000001'),'99');
});

test('a station published after the map was generated is still available without a false group',async()=>{
  const handle = workerHandler({}, {}, async()=>Response.json({schemaVersion:1, stations}),
    stationGroups(Uint8Array.of(1,49,1)));
  const response = await handle(request(query));
  assert.equal(response.status,200);
  assert.equal(Object.hasOwn(await response.json(),'stationGroup'),false);
});

test('redirects are rejected without sending provider credentials to another host',async()=>{
  const cache={get:async()=>null,set:async()=>{}};
  const calls=[];
  const handle=workerHandler({DATA_GO_KR_SERVICE_KEY:'test'},cache,async (url,options)=>{
    calls.push([new URL(url).hostname,options.redirect]);
    if (calls.length===1) return Response.json({schemaVersion:1,stations});
    return Response.redirect('https://unexpected.invalid/',302);
  },groups);
  const res=await handle(request(query));
  assert.equal(res.status,502);
  assert.equal((await res.json()).code,'UPSTREAM_HTTP_ERROR');
  assert.deepEqual(calls,[['softm.github.io','manual'],['apis.data.go.kr','manual']]);
});
