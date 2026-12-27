import {pageWidth,replayParts} from './replay-parts.mjs';
// Run after prepare-base.mjs. An isolated workerd D1 only. No external API or credentials.
// Keep a second day to account for replacing occupied slots, including index writes.
import {Miniflare,convertV4MiniflareOptions} from 'miniflare';
import {readFileSync} from 'node:fs';
import {gunzipSync} from 'node:zlib';
import assert from 'node:assert/strict';
import {localDb} from '../tests/support/local-db.mjs';
import {stationGroups} from '../lib/station-groups.js';
import {chargerIndex} from '../lib/charger-index.js';
import {collectMinute} from '../lib/collect-minute.js';
import {batchReader,head,readGroup} from '../lib/minute-store.js';
import {columns} from '../lib/patch.js';

const binary=name=>Uint8Array.from(readFileSync('.compiled/'+name+'.bin')).buffer;
const groups=chargerIndex(stationGroups(binary('station-groups')),binary('charger-ids'));
const src=localDb('.compiled/base.sql');
const original=await head(src),start=original.coverage*1000;
const ids=columns.map(()=>[]);
for(const [id,g] of Object.entries(JSON.parse(gunzipSync(readFileSync('data/station-groups.json.gz')))))ids[g-1].push(id);
const samples=[];
for(const [i,column] of columns.entries()){
  const group=await readGroup(src,column,original);
  samples.push(ids[i].slice(0,400).map(statId=>({statId,chgerId:group.station(statId).chargers[0].id})));
}
const mf=new Miniflare(convertV4MiniflareOptions({cf:false,script:'export default {}',modules:true,d1Databases:['EV_DB']}));
const blank=()=>({read:0,written:0,queries:0});
let stats=blank(),high=0;
function count(r){
  assert.ok(r.success&&Number.isFinite(r.meta.rows_read)&&Number.isFinite(r.meta.rows_written));
  stats.read+=r.meta.rows_read;
  stats.written+=r.meta.rows_written;
  stats.queries++;
  high=Math.max(high,r.meta.size_after);
  return r;
}
try {
  const d1=await mf.getD1Database('EV_DB');
  for(const stmt of readFileSync('migrations/0001_status.sql','utf8').split(';').filter(x=>x.trim()))await d1.prepare(stmt).run();
  for(const r of src.prepare("SELECT * FROM status_patch WHERE kind='BASE' ORDER BY slot").all().results)
    await d1.prepare("INSERT INTO status_patch(slot,kind,generation,seq,coverage,payload) VALUES(?,'BASE',?,0,?,?)")
      .bind(r.slot,r.generation,r.coverage,r.payload).run();
  function wrap(stmt){
    return {stmt,bind:(...args)=>wrap(stmt.bind(...args)),async first(){return count(await stmt.all()).results[0]??null},
      async all(){return count(await stmt.all())},async run(){return count(await stmt.run())}};
  }
  const db={prepare:s=>wrap(d1.prepare(s)),batch:async batch=>(await d1.batch(batch.map(x=>x.stmt))).map(count)};
  const days=Number(process.argv[2]||2);
  let clock;
  for(let day=1;day<=days;day++){
    stats=blank();
    let calls=0;
    for(let j=1;j<=1440;j++){
      const n=(day-1)*1440+j;
      clock=start+n*60000;
      const stamp=new Date(clock+32400000-1000).toISOString().slice(0,19).replace(/\D/g,'');
      const rows=samples.flatMap(a=>a.slice(0,n%360===0?400:4)).map((c,i)=>({...c,stat:(i+n)%2?'2':'3',statUpdDt:stamp}));
      const pages=[];
      for(let i=0;i<rows.length;i+=pageWidth)pages.push(JSON.stringify({resultCode:'00',totalCount:rows.length,pageNo:pages.length+1,items:{item:rows.slice(i,i+pageWidth)}}));
      const result=await collectMinute({db,groups,serviceKey:'offline',limit:5000,scheduledTime:clock,now:()=>clock,
        partition:replayParts(db,groups,pages)});
      calls+=result.pages;
      assert.equal(result.seq,n);
      if(j%360===0)console.log(JSON.stringify({local:true,day,minutes:j,calls,...stats,high}));
    }
  }
  for (const width of [1,2,4,8]){
    const probes=[];
    for(let g=0;g<32;g++){
      const pick=Array.from({length:width},(_,i)=>ids[(g+i)%32].slice(0,96/width)).flat();
      const reader=batchReader(db,groups,()=>clock);
      stats=blank();
      const result=await reader(pick);
      assert.equal(result.stations.length,96);
      assert.equal(stats.written,0);
      probes.push(stats.read);
      stats=blank();
      await reader(pick);
      assert.equal(stats.read,1);
      assert.equal(stats.written,0);
    }
    console.log(JSON.stringify({local:true,groups:width,stations:96,coldRead:{min:Math.min(...probes),mean:probes.reduce((a,b)=>a+b)/32,max:Math.max(...probes)},warmRead:1}));
  }
} finally {await mf.dispose()}
