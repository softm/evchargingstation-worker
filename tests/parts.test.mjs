import test from 'node:test';
import assert from 'node:assert/strict';
import {pack} from '../lib/patch.js';
import {batchReader} from '../lib/minute-store.js';
import {localDb} from './support/local-db.mjs';
import {parts,decodePart} from '../lib/status-parts.js';
import {stationGroups} from '../lib/station-groups.js';
import {compileSlots} from '../lib/station-slots.js';
import {chargerIndex} from '../lib/charger-index.js';

const epoch=Date.parse('2026-12-27T00:00:00Z')/1000;
const id=n=>'K'+String(n).padStart(3,'0');
function build(n=200){
  const ids=Array.from({length:n},(_,i)=>id(i));
  const mapping=new Uint8Array(1+5*n);
  mapping[0]=4;
  ids.forEach((s,i)=>mapping.set([...new TextEncoder().encode(s),i%2+1],1+i*5));
  const index=stationGroups(mapping);
  const slots=compileSlots(ids);
  const bytes=Buffer.alloc(8+n*4+slots.byteLength);
  bytes.writeUInt32BE(n);
  bytes.writeUInt32BE(slots.length,4+n*4);
  slots.forEach((num,i)=>bytes.writeUInt32BE(num,8+n*4+4*i));
  const meta=Buffer.from(JSON.stringify({generation:'r',patterns:[['KK','01','02']]}));
  return chargerIndex(index,Uint8Array.from(Buffer.concat([bytes,meta])).buffer);
}
test('compiled station matches remain exact through collisions and legacy patterns',()=>{
  const groups=build();
  for(let n=0;n<200;n++){
    assert.equal(groups.validatedColumn(id(n),'02','KK'),n%2?'g02':'g01');
    assert.equal(groups.identity(id(n),'01'),n*65536+1);
    assert.equal(groups.accepts(id(n),'KK'),false);
    assert.equal(groups.accepts(id(n),'01','MM'),false);
  }
  for(const s of ['K','K00','K0001','K995','',null])assert.equal(groups.accepts(s,'01'),false);
});
test('bounded page assembly rejects missing or overlapping pages, mismatched totals and bad identity',()=>{
  const groups=build();
  function page(n,values,total=3,stat='2'){
    const item=values.map(i=>({statId:id(i),chgerId:'01',stat,statUpdDt:'20261227090000'}));
    return decodePart(JSON.stringify({resultCode:'00',totalCount:total,pageNo:n,items:{item}}),groups,n,2,undefined,epoch);
  }
  const a=parts();
  assert.equal(a.add(page(1,[0,1])),false);
  assert.throws(()=>a.finish(),/INCOMPLETE_PAGE/);
  assert.throws(()=>a.add(page(2,[1])),/OVERLAPPING_PAGES/);
  const b=parts();
  b.add(page(1,[0,1]));
  assert.throws(()=>b.add(page(2,[1,2],4)),/TOTAL_CHANGED/);
  assert.throws(()=>parts().add(page(1,[0,201])),/MAPPING_REQUIRED/);
  const c=parts();
  c.add(page(1,[0,1]));assert(c.add(page(2,[2])));
  const {count,patches}=c.finish();
  assert.equal(count,3);
  assert.deepEqual(JSON.parse(patches[0]).map(x=>x[0]),[id(0),id(2)]);
  assert.equal(JSON.parse(patches[1])[0][0],id(1));
});
test('partial BASE reads preserve arbitrary alignment, sparse ids, same group cache misses and per-id changes',async()=>{
  const db=localDb(),catalog=build(200);
  const ranges=new Map();
  for(let n=1;n<=2;n++){
    const rows=Array.from({length:100},(_,i)=>[id(2*i+n-1),'01','11','2',epoch-50,epoch]);
    const payload=pack(rows),width=atob(payload).charCodeAt(0);
    rows.forEach(([s],i)=>ranges.set(s,{width,start:1+i*(width+11),size:width+11}));
    db.prepare("INSERT INTO status_patch(slot,kind,generation,seq,coverage,payload) VALUES(?,'BASE','r',0,?,?)").bind(n,epoch,payload).run();
  }
  const change=i=>[id(i),'01','3',epoch+1,epoch+2];
  db.prepare("INSERT INTO status_patch(slot,kind,generation,seq,coverage,g01,g02) VALUES(33,'DELTA','r',1,?,?,?)")
    .bind(epoch+2,JSON.stringify([change(0),change(10)]),JSON.stringify([change(1),change(199)])).run();
  const projected={...catalog,range:s=>({...ranges.get(s)}),rangeGeneration:'r'};
  const now=()=>(epoch+3)*1000;
  const a=batchReader(db,projected,now),b=batchReader(db,catalog,now);
  for(const ids of [[0,1,22,19,198,199],[2,10],[1,78,12,4],[199],Array.from({length:96},(_,i)=>i*2)].map(x=>x.map(id))){
    assert.deepEqual(await a(ids),await b(ids));
    const before=db.queries;
    await a(ids);assert.equal(db.queries,before+1);
  }
});
test('a failed page or a stale owner cannot partially publish the partitioned collector',async()=>{
  const {collectMinute}=await import('../lib/collect-minute.js');
  const {head,publish,reserveCall}=await import('../lib/minute-store.js');
  const db=localDb(),groups=build();
  for(let n=1;n<=32;n++)db.prepare("INSERT INTO status_patch(slot,kind,generation,seq,coverage,payload) VALUES(?,'BASE','r',0,?,?)")
    .bind(n,epoch,pack([[id(n-1),'01','11','2',epoch-120,epoch]])).run();
  const tick=async (i,ok)=>{
    const time=(epoch+i*60)*1000;
    const partition={buffer:parts(),async page(m,total,limit){
      await reserveCall(db,m.minute,limit);
      const item={statId:id(ok?m.pages:0),chgerId:'01',stat:'3',statUpdDt:'20261227090100'};
      return decodePart(JSON.stringify({resultCode:'00',totalCount:2,pageNo:m.pages+1,items:[item]}),groups,m.pages+1,1,total,m.coverage);
    },commit:(state,m,patches)=>publish(db,state,m,null,patches)};
    return collectMinute({db,groups,serviceKey:'fixture',limit:6,scheduledTime:time,now:()=>time,partition});
  };
  await assert.rejects(()=>tick(1,false),/OVERLAPPING_PAGES/);
  assert.equal((await head(db)).seq,0);
  const result=await tick(2,true);
  assert.equal(result.seq,1);
  assert.equal(result.pages,2);
  assert.equal(result.changes,2);
  assert.equal((await tick(2,true)).result,'duplicate');
  const data=await batchReader(db,groups,()=>(epoch+120)*1000)([id(0),id(1)]);
  assert.deepEqual(data.stations.map(s=>s.chargers[0].status),['3','3']);
});
test('segmented compaction matches full reads across ring wrap and rejects stale segments',async()=>{
  const {compact,compactSegment}=await import('../lib/segments.js');
  const {readGroup}=await import('../lib/minute-store.js');
  for(const stations of [1,4,5,47,101]){
    const db=localDb(),rows=[];
    for(let i=0;i<stations;i++)for(const cid of ['01','02'])rows.push([id(i),cid,'11','2',epoch-50,epoch]);
    db.prepare("INSERT INTO status_patch(slot,kind,generation,seq,coverage,payload) VALUES(1,'BASE','r',48,?,?)")
      .bind(epoch,pack(rows)).run();
    const delta=n=>rows.map(([s,c],k)=>[s,c,(n+k)%2?'2':'3',epoch+n,epoch+n]);
    for(let n=49;n<=79;n++)db.prepare("INSERT INTO status_patch(slot,kind,generation,seq,coverage,g01) VALUES(?,'DELTA','r',?,?,?)")
      .bind(33+(n-1)%64,n,epoch+n,JSON.stringify(delta(n))).run();
    const last={generation:'r',seq:79},groups={rangeGeneration:'r',record:(s,c)=>Number(s.slice(1))*2+Number(c)-1};
    const full=await readGroup(db,'g01',last);
    full.apply(delta(80));
    const merged=await compact(db,groups,last,1,JSON.stringify(delta(80)),(...args)=>compactSegment(db,...args));
    assert.equal(merged,full.encode());
    await assert.rejects(()=>compact(db,groups,last,1,null,(...args)=>{
      db.prepare('UPDATE status_patch SET seq=80 WHERE slot=1').run();
      return compactSegment(db,...args);
    }),/RELOAD_REQUIRED/);
  }
});
test('compact page keys reject cross-page duplicates and invalid offsets',()=>{
  const page=key=>({length:1,total:2,keys:new Uint32Array([key]),fragments:[]});
  for(const i of [1,8,65537,2097151]){
    const m=parts();m.add(page(i));
    assert.throws(()=>m.add(page(i)),/OVERLAPPING_PAGES/);
  }
  for(const i of [0,-1,2097152])assert.throws(()=>parts().add(page(i)),/MAPPING_REQUIRED/);
});
