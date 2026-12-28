import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { gzipSync, gunzipSync } from 'node:zlib';
import { parseSnapshot } from '../scripts/inventory.mjs';
import { assign, initialGroups } from '../scripts/district-groups.mjs';
import { stationGroups } from '../lib/station-groups.js';

function fixture() {
  const stamp='2026-12-27T16:40:48Z';
  const region={schemaVersion:1,mode:'snapshot',regionCode:'11',complete:true,
    generatedAt:stamp,inventoryUpdatedAt:stamp,
    stations:Array.from({length:32},(_,n)=>({
      id:'S'+String(n).padStart(3,'0'),regionCode:'11',districtCode:String(11001+n),
      lat:37+n/100,lng:127+n/50,chargers:[{id:'01'},{id:'02'}]
    }))};
  const manifest={schemaVersion:1,mode:'snapshot',generatedAt:stamp,inventoryUpdatedAt:stamp,
    totalStations:32,totalChargers:64,regions:[{
      code:'11',path:'releases/20261227T164048-95885f26b7/regions/11.json.gz',
      stationCount:32,chargerCount:64,encoding:'gzip'
    }]};
  function read() {
    const source=Buffer.from(JSON.stringify(region));
    const zip=gzipSync(source);
    Object.assign(manifest.regions[0],{originalBytes:source.length,compressedBytes:zip.length});
    return parseSnapshot(manifest,async()=>zip);
  }
  return {region,manifest,read};
}

test('initial allocation is deterministic and a new station inherits its district',async()=>{
  const {inventory,districts}=await fixture().read();
  const locked=initialGroups(districts);
  assert.deepEqual(initialGroups(new Map([...districts].reverse())),locked);
  const original=assign(inventory,locked);
  assert.equal(original.groups.length,32);
  inventory.set('00000001',{district:'11001',chargers:10});
  const {mapping}=assign(inventory,locked);
  assert.equal(mapping['00000001'],mapping.S000);
  for (const [id,group] of Object.entries(original.mapping)) assert.equal(mapping[id],group);
  inventory.set('00000002',{district:'11999',chargers:4});
  assert.throws(()=>assign(inventory,locked),/Unassigned district/);
  assert.throws(()=>assign(inventory,{...locked,11001:33}),/Invalid district/);
});

test('unverified or incomplete input must fail before publishing',async()=>{
  for (const change of [
    f=>f.region.complete=false,
    f=>f.manifest.mode='demo',
    f=>f.manifest.regions[0].path='../secret',
    f=>f.manifest.totalChargers++,
    f=>f.region.inventoryUpdatedAt='2026-01-01T00:00:00Z',
    f=>f.region.stations[0].id=f.region.stations[1].id,
    f=>f.region.stations[0].districtCode='',
    f=>f.region.stations[0].districtCode='41210',
    f=>f.region.stations[0].chargers[0].id='02'
  ]) {
    const f=fixture();
    change(f);
    await assert.rejects(f.read());
  }
});

test('batch mapping preserves exact IDs and keeps unknown records for reconciliation',()=>{
  const groups=stationGroups(Uint8Array.of(3,48,48,49,1,49,0,0,32)); // "001", "1"
  assert.equal(groups.column('001'),'g01');
  assert.equal(groups.column('1'),'g32');
  for (const value of [1,'01',undefined,'__proto__','',null]) assert.equal(groups.column(value),null);
  const changes=[{statId:'001',chgerId:'01'},{statId:'1',chgerId:'07'},
    {statId:'002',chgerId:'01'},{statId:'001',chgerId:'02'}];
  const {byGroup,unmatched}=groups.groupChanges(changes);
  assert.deepEqual(byGroup.g01,[changes[0],changes[3]]);
  assert.deepEqual(byGroup.g32,[changes[1]]);
  assert.deepEqual(unmatched,[changes[2]]);
  assert.throws(()=>stationGroups(new Uint8Array([8,1])),/Invalid/);
});

test('every published station has the identical g01..g32 value in the Worker bundle',()=>{
  const file=path=>readFileSync(new URL('../'+path,import.meta.url));
  const map=JSON.parse(gunzipSync(file('data/station-groups.json.gz')));
  const meta=JSON.parse(file('data/station-groups.meta.json'));
  const index=stationGroups(file('.compiled/station-groups.bin'));
  assert.equal(index.count,meta.stations);
  assert.equal(Object.keys(map).length,meta.stations);
  const counts=new Map();
  for (const [id,group] of Object.entries(map)) {
    const column=index.column(id);
    assert.equal(column,'g'+String(group).padStart(2,'0'));
    counts.set(group,(counts.get(group)||0)+1);
  }
  assert.equal(counts.size,32);
  for(const item of meta.groups) assert.equal(counts.get(item.group),item.stations);
});

test('single-pass lookup checks operator and charger independently for each station',async()=>{
  const {chargerIndex}=await import('../lib/charger-index.js');
  const mapping=stationGroups(Uint8Array.of(1,65,1,66,32).buffer);
  const meta=new TextEncoder().encode(JSON.stringify({generation:'r',patterns:[['AA','01'],['BB','02']]}));
  const bytes=new Uint8Array(12+meta.length),v=new DataView(bytes.buffer);
  v.setUint32(0,2);v.setUint32(8,1);bytes.set(meta,12);
  const index=chargerIndex(mapping,bytes.buffer);
  assert.equal(index.validatedColumn('A','01','AA'),'g01');
  assert.equal(index.validatedColumn('B','02','BB'),'g32');
  for(const args of [['A','AA'],['B','01'],['A','01','BB'],['C','01']]){
    assert.equal(index.validatedColumn(...args),null);
    assert.equal(index.accepts(...args),false);
  }
});
