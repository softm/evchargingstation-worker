// Offline time-compressed replay. Never contacts the provider or a remote D1.
import {localDb} from '../tests/support/local-db.mjs';
import {readFileSync} from 'node:fs';
import {gunzipSync} from 'node:zlib';
import assert from 'node:assert/strict';
import {stationGroups} from '../lib/station-groups.js';
import {chargerIndex} from '../lib/charger-index.js';
import {collectMinute} from '../lib/collect-minute.js';
import {head,readGroup,diagnostics} from '../lib/minute-store.js';
import {columns} from '../lib/patch.js';
const binary=name=>Uint8Array.from(readFileSync('.compiled/'+name+'.bin')).buffer;
const groups=chargerIndex(stationGroups(binary('station-groups')),binary('charger-ids'));
const db=localDb('.compiled/base.sql');
const original=await head(db),start=original.coverage*1000;
const byGroup=columns.map(()=>[]);
const catalog=JSON.parse(gunzipSync(readFileSync('data/station-groups.json.gz')));
for(const [id,g] of Object.entries(catalog))byGroup[g-1].push(id);
const sample=[];
for(const [i,key] of columns.entries()){
  const group=await readGroup(db,key,original);
  sample.push(byGroup[i].slice(0,400).map(id=>{
    const c=group.station(id).chargers[0];
    assert.ok(groups.accepts(id,c.id));
    return {statId:id,chgerId:c.id};
  }));
}
const kst=ms=>new Date(ms+32400000).toISOString().slice(0,19).replace(/\D/g,'');
const times=[],cpu=[],maximum={};
const count=Number(process.argv[2]||1440);
const expected=new Map();
for(let n=1;n<=count;n++){
  const clock=start+n*60000+30000;
  const peak=n%360===0;
  const stamp=kst(clock-1000);
  const rows=sample.flatMap(list=>list.slice(0,peak?400:4)).map((station,i)=>{
    const stat=(n+i)%2?'3':'2';
    expected.set(station.statId,stat);
    return {...station,stat,statUpdDt:stamp};
  });
  const pages=[];
  for(let i=0;i<rows.length;i+=9999)pages.push(JSON.stringify({resultCode:'00',totalCount:rows.length,pageNo:pages.length+1,items:{item:rows.slice(i,i+9999)}}));
  const go=performance.now(),before=process.cpuUsage();
  const out=await collectMinute({db,groups,serviceKey:'offline',limit:5000,scheduledTime:clock,now:()=>clock,fetcher:async url=>{
    assert.equal(url.searchParams.get('period'),'2');
    return new Response(pages[Number(url.searchParams.get('pageNo'))-1]);
  }});
  const dt=process.cpuUsage(before);cpu.push((dt.user+dt.system)/1000);times.push(performance.now()-go);
  assert.equal(out.seq,n);
  assert.equal(out.changes,rows.length);
  assert.equal(out.pages,pages.length);
  if(peak)maximum[n]=[rows.length,cpu.at(-1)];
  const index=n%32,view=await readGroup(db,columns[index],await head(db));
  for(const {statId} of sample[index].slice(0,peak?400:4))assert.equal(view.station(statId).chargers[0].status,expected.get(statId));
}
const current=await head(db);
for(const [i,column] of columns.entries()){
  const view=await readGroup(db,column,current);
  for(const {statId} of sample[i])if(expected.has(statId))assert.equal(view.station(statId).chargers[0].status,expected.get(statId));
}
function stats(values){
  values.sort((a,b)=>a-b);
  return {median:values[Math.floor(count/2)],p95:values[Math.floor(count*.95)],max:values.at(-1)};
}
console.log(JSON.stringify({simulation:true,generation:original.generation,minutes:count,changedStations:expected.size,
  cpuLocalMs:stats(cpu),wallLocalMs:stats(times),peakSamples:maximum,rows:db.prepare('SELECT kind,COUNT(*) n FROM status_patch GROUP BY kind').all().results,
  events:db.prepare('SELECT COUNT(*) n,SUM(calls) calls FROM collection_minute').first(),
  maxDelta:db.prepare("SELECT MAX("+columns.map(k=>'coalesce(length('+k+'),0)').join('+')+") n FROM status_patch WHERE kind='DELTA'").first(),
  bytes:db.prepare('SELECT page_count*page_size n FROM pragma_page_count,pragma_page_size').first(),
  last:(await diagnostics(db,current.coverage*1000)).last}));
