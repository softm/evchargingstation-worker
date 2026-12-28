// Exhaustively compare a published inventory with an independently loaded D1
// snapshot via the read-only batch path at the snapshot's own time. No live API.
import {readFileSync} from 'node:fs';
import {gunzipSync} from 'node:zlib';
import {join} from 'node:path';
import assert from 'node:assert/strict';
import {localDb} from '../tests/support/local-db.mjs';
import {batchReader,head} from '../lib/minute-store.js';
import {stationGroups} from '../lib/station-groups.js';
const [root,base='.compiled/base.sql']=process.argv.slice(2);
const data=JSON.parse(readFileSync(join(root,'manifest.json')));
const db=localDb(base);
const release=await head(db);
assert.equal(release.coverage*1000,Date.parse(data.statusCoverageAt));
const groups=stationGroups(Uint8Array.from(readFileSync('.compiled/station-groups.bin')).buffer);
const read=batchReader(db,groups,()=>release.coverage*1000,release.generation);
const seen=new Set();
let chargers=0,batches=0;
for(const r of data.regions){
  assert.equal(r.path.split('/')[1],release.generation);
  const {stations}=JSON.parse(gunzipSync(readFileSync(join(root,r.path))));
  const sorted=Map.groupBy(stations,s=>groups.column(s.id));
  for(const list of sorted.values())for(let i=0;i<list.length;i+=96){
    const rows=list.slice(i,i+96),out=await read(rows.map(s=>s.id));
    assert.equal(out.stations.length,rows.length);
    batches++;
    for(const [j,s] of rows.entries()){
      const copy=out.stations[j];
      assert(!seen.has(s.id));seen.add(s.id);
      assert.equal(copy.stationId,s.id);
      assert.equal(copy.regionCode,s.regionCode);
      assert.equal(copy.chargers.length,s.chargers.length);
      for(const c of s.chargers){
        const v=copy.chargers.find(x=>x.id===c.id);
        assert.equal(v.status,c.status);
        assert.equal(Date.parse(v.statusChangedAt),Date.parse(c.statusChangedAt));
        assert.equal(Date.parse(v.observedAt),Date.parse(c.observedAt));
        chargers++;
      }
    }
  }
}
assert.equal(seen.size,data.totalStations);assert.equal(chargers,data.totalChargers);
console.log(JSON.stringify({generation:release.generation,batches,stations:seen.size,chargers,distinctGroups:new Set([...seen].map(x=>groups.column(x))).size}));
