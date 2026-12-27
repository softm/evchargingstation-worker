// Smoke test the actual Wrangler bundle, without network access or provider keys.
import { Miniflare, Response, convertV4MiniflareOptions } from 'miniflare';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import { gunzipSync } from 'node:zlib';
import { strict as assert } from 'node:assert';
import { shard } from '../lib/shards.js';

const file = name => fileURLToPath(new URL('../'+name, import.meta.url));
const index = file('dist/index.js');
const moduleName = readFileSync(index,'utf8').match(/["']\.\/([a-z0-9-]+station-groups\.bin)["']/)?.[1];
assert.ok(moduleName,'Missing data module in compiled Worker');
const stations = JSON.parse(gunzipSync(readFileSync(file('data/station-groups.json.gz'))));
const id = Object.keys(stations)[0];
const observed = new Date().toISOString();
const inventory = {schemaVersion:1, stations:{[id]:['11','TEST',observed,[['01','2',observed]]]}};
const unknown = [];
const mf = new Miniflare(convertV4MiniflareOptions({
  cf:false,
  compatibilityDate:'2026-10-01',modulesRoot:file('dist'),
  modules:[{type:'ESModule',path:index},{type:'Data',path:file('dist/'+moduleName)}],
  outboundService:async req=>{
    if (req.url==='https://softm.github.io/evchargingstation-worker/data/manifest.json') {
      return Response.json({schemaVersion:1,mode:'snapshot',totalStations:1,inventoryUpdatedAt:observed,statusCoverageAt:observed});
    }
    if (req.url==='https://softm.github.io/evchargingstation-worker/data/status-v1/'+shard(id)+'.json') return Response.json(inventory);
    unknown.push(req.url);
    return new Response(null,{status:403});
  }
}));
try {
  const run = (path,options={}) => mf.dispatchFetch('https://test.invalid/api/'+path,options);
  const health=await run('health');
  assert.equal(health.status,200);
  assert.equal((await health.json()).knownStations,1);
  const path='status?stationId='+id+'&region=11';
  const result=await run(path,{headers:{Origin:'https://ev.softm.net'}});
  assert.equal(result.status,200);
  assert.equal(result.headers.get('access-control-allow-origin'),'https://ev.softm.net');
  const body=await result.json();
  assert.equal(body.stationGroup,'g'+String(stations[id]).padStart(2,'0'));
  assert.equal(body.scheduled,true);
  assert.equal(body.observedAt,observed);
  assert.equal((await run(path.replace('region=11','region=12'))).status,404);
  assert.equal((await run('health',{method:'POST'})).status,405);
  assert.equal((await run('health',{headers:{Origin:'https://invalid.example'}})).status,403);
  assert.equal(unknown.length,0);
  console.log('Local workerd: health, station mapping, origin, method and region checks passed');
} finally {
  await mf.dispose();
}
