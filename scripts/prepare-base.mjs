// Validate the entire immutable release before producing a D1 import. No network.
import {mkdir,readFile,writeFile,rename} from 'node:fs/promises';
import {join} from 'node:path';
import {gunzipSync} from 'node:zlib';
import assert from 'node:assert/strict';
import {getSnapshot} from './inventory.mjs';
import {assign} from './district-groups.mjs';
import {compileSlots} from '../lib/station-slots.js';
import {pack,seconds,openGroup} from '../lib/patch.js';

const root=process.argv[2]??'.pages/data', out='.compiled';
const read=async file=>JSON.parse(await readFile(file,'utf8'));
const manifest=await read(join(root,'manifest.json'));
const inventory=await getSnapshot(root);
const generation=inventory.release;
const coverage=seconds(manifest.statusCoverageAt);
assert.ok(Number.isInteger(coverage)&&coverage>0&&coverage<=seconds(manifest.generatedAt)+60);
const {mapping}=assign(inventory.inventory,await read('data/district-groups.json'));
assert.deepEqual({...mapping},JSON.parse(gunzipSync(await readFile('data/station-groups.json.gz'))),'Rebuild the mapping against this release first');
const buckets=Array.from({length:32},()=>[]);
const patterns=[],patternIds=new Map(),catalog=new Map();
for(const info of manifest.regions){
  const region=JSON.parse(gunzipSync(await readFile(join(root,info.path))));
  assert.equal(region.statusCoverageAt,manifest.statusCoverageAt);
  for(const station of region.stations){
    const pattern=[station.operatorId,...station.chargers.map(c=>c.id).sort()];
    const json=JSON.stringify(pattern);
    if(!patternIds.has(json)){patternIds.set(json,patterns.length);patterns.push(pattern)}
    catalog.set(station.id,patternIds.get(json));
    for(const c of station.chargers){
      const stamp=c.statusChangedAt?seconds(c.statusChangedAt):0;
      const observed=seconds(c.observedAt);
      assert.ok(Number.isInteger(stamp)&&stamp<=seconds(manifest.generatedAt)+60&&observed<=seconds(manifest.generatedAt)+60);
      buckets[mapping[station.id]-1].push([station.id,c.id,info.code,String(c.status),stamp,observed]);
    }
  }
}
const index=Buffer.alloc(4+catalog.size*4);
index.writeUInt32BE(catalog.size);
const sortedIds=[...catalog.keys()].sort();
sortedIds.forEach((id,i)=>index.writeUInt32BE(catalog.get(id),4+4*i));
const table=compileSlots(sortedIds);
const slots=Buffer.alloc(4+table.byteLength);
slots.writeUInt32BE(table.length);
table.forEach((n,i)=>slots.writeUInt32BE(n,4+i*4));
const ids=Buffer.concat([index,slots,Buffer.from(JSON.stringify({generation,patterns}))]);
const ranges=Buffer.alloc(sortedIds.length*6);
const indices=new Map(sortedIds.map((id,i)=>[id,i]));
const sizes=[],sql=[await readFile('migrations/0001_status.sql','utf8')];
// A Wrangler remote file import is atomic. Preserve the minute ledger on re-seed.
sql.push("CREATE TABLE ev_pending(slot INTEGER PRIMARY KEY CHECK(slot BETWEEN 1 AND 32),payload TEXT NOT NULL);");
for(const [i,rows] of buckets.entries()){
  const payload=pack(rows);
  sizes.push(payload.length);
  const raw=atob(payload),width=raw.charCodeAt(0);
  for(let off=1;off<raw.length;off+=width+11){
    const id=raw.slice(off,raw.indexOf('\0',off)),at=indices.get(id)*6;
    assert.ok(Number.isInteger(at));
    if(!ranges[at]){
      ranges[at]=width;
      ranges.writeUIntBE(off,at+1,3);
    }
    ranges.writeUInt16BE(1+ranges.readUInt16BE(at+4),at+4);
  }
  const group=openGroup(payload);
  assert.equal(group.size,rows.length);
  let current,loaded;
  for(const [id,cid,region,code,at,seen] of rows){
    if(current!==id){loaded=group.station(id);current=id}
    assert.equal(loaded.regionCode,region);
    const c=loaded.chargers.find(c=>c.id===cid);
    assert.ok(c&&c.status===code&&(at?seconds(c.statusChangedAt)===at:!c.statusChangedAt)&&seconds(c.observedAt)===seen);
  }
  sql.push(`INSERT INTO ev_pending(slot,payload) VALUES(${i+1},'');`);
  for(let p=0;p<payload.length;p+=80000)sql.push(`UPDATE ev_pending SET payload=payload||'${payload.slice(p,p+80000)}' WHERE slot=${i+1};`);
}
// Fail the entire remote import before touching the published generation on
// an incomplete, duplicated or backwards seed or a concurrent Cron lease.
sql.push(`INSERT INTO ev_pending(slot,payload) SELECT 0,'' WHERE
  (SELECT COUNT(*) FROM ev_pending WHERE length(payload)>0)<>32
  OR EXISTS(SELECT 1 FROM status_patch WHERE coverage>=${coverage} OR generation='${generation}')
  OR EXISTS(SELECT 1 FROM collection_minute WHERE result='running' AND minute>=unixepoch()/60-1);`);
sql.push(`INSERT OR REPLACE INTO status_patch(slot,kind,generation,seq,coverage,payload)
  SELECT slot,'BASE','${generation}',0,${coverage},payload FROM ev_pending;`);
sql.push("DELETE FROM status_patch WHERE kind='DELTA';","DROP TABLE ev_pending;");
await mkdir(out,{recursive:true});
for(const [file,content] of [['base.sql',sql.join('\n')+'\n'],['charger-ids.bin',ids],['ranges.bin',Buffer.concat([Buffer.from(generation+'\n'),ranges])]]){
  await writeFile(join(out,file+'.new'),content);
  await rename(join(out,file+'.new'),join(out,file));
}
console.log(JSON.stringify({generation,coverage,stations:catalog.size,chargers:inventory.totalChargers,groups:sizes.length,
 maxBaseBytes:Math.max(...sizes),totalBaseBytes:sizes.reduce((a,b)=>a+b,0),catalogBytes:ids.length}));

await import('./compile-groups.mjs');
