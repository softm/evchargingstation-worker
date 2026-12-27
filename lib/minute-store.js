import {selectBases} from './selected-base.js';
import {columns,check,openGroup} from './patch.js';
import {validStationId} from './station-groups.js';
import {StatusError} from './status-service.js';

const top='SELECT generation,seq,coverage FROM status_patch ORDER BY seq DESC LIMIT 1';
const fields=columns.join(',');
const slotOf=seq=>33+(seq-1)%64;
export async function head(db){
  const info=await db.prepare(top).first();
  check(info?.generation && info.coverage>0,'NO_BASE');
  return info;
}
// Load only cache misses. Each BASE has its own cursor, but the minute rows
// are shared: scan each needed slot once, selecting only the requested columns.
async function readGroups(db,keys,latest,wanted,groups,rpc) {
  const bases=wanted&&rpc?await Promise.all(keys.map(async column=>{
    const ids=wanted.get(column).slice().sort(),parts=[];
    for(let i=0;i<ids.length;i+=32)parts.push(rpc.base(column,ids.slice(i,i+32),latest));
    const results=await Promise.all(parts);
    const seq=results[0].seq;
    check(results.every(b=>b.seq===seq),'RELOAD_REQUIRED');
    const group=openGroup(btoa(results.map((b,i)=>atob(b.encoded).slice(i?1:0)).join('')));
    return {column,seq,group,ids:new Set(ids)};
  })):wanted?await selectBases(db,keys,latest,wanted,groups):await Promise.all(keys.map(async column=>{
    const slot=columns.indexOf(column)+1;
    check(slot>0,'INVALID_GROUP',400);
    const row=await db.prepare("SELECT seq,payload FROM status_patch WHERE slot=? AND generation=? AND kind='BASE'")
      .bind(slot,latest.generation).first();
    check(row && row.seq<=latest.seq && latest.seq-row.seq<=64,'RELOAD_REQUIRED');
    return {column,seq:row.seq,group:openGroup(row.payload)};
  }));
  let next=Math.min(...bases.map(b=>b.seq))+1;
  while(next<=latest.seq){
    // Split at wraparound. Limit each response even when DELTAs approach 2 MB.
    const lo=slotOf(next),end=Math.min(latest.seq,next+96-lo,next+(rpc?3:15));
    const pending=bases.filter(b=>b.seq<end);
    const fields=pending.map(b=>'CASE WHEN seq>? THEN '+b.column+' END AS '+b.column).join(',');
    const query="SELECT slot,seq,"+fields+" FROM status_patch NOT INDEXED WHERE slot BETWEEN ? AND ? AND generation=? AND kind='DELTA' ORDER BY slot";
    const results=rpc?await rpc.window(pending.map(({column,seq,ids})=>({column,seq,ids})),lo,slotOf(end),latest.generation)
      :(await db.prepare(query).bind(...pending.map(b=>b.seq),lo,slotOf(end),latest.generation).all()).results;
    check(results.length===end-next+1,'PATCH_GAP');
    for(const patch of results) {
      check(patch.slot===slotOf(next) && patch.seq===next,'PATCH_GAP');
      for(const b of pending){
        if(b.seq>=next)continue;
        check(b.seq===next-1,'PATCH_GAP');
        if(patch[b.column]){
          const delta=JSON.parse(patch[b.column]);
          b.group.apply(b.ids?delta.filter(row=>b.ids.has(row[0])):delta);
        }
        b.seq=next;
      }
      next++;
    }
  }
  return bases.map(b=>b.group);
}
export async function readGroup(db,column,latest) {
  return (await readGroups(db,[column],latest))[0];
}
export async function claim(db,minute,latest){
  // Only one invocation can take a minute. A timed-out run cannot commit after a newer claim.
  const day=Math.floor((minute+540)/1440);
  const stmt=db.prepare(`INSERT INTO collection_minute(slot,minute,generation,result,kst_day,used)
    SELECT ?,?,?,'running',?,COALESCE((SELECT used FROM collection_minute WHERE kst_day=? ORDER BY minute DESC LIMIT 1),0)
    WHERE NOT EXISTS(SELECT 1 FROM collection_minute WHERE minute>=?)
    ON CONFLICT(slot) DO UPDATE SET minute=excluded.minute,generation=excluded.generation,
    result='running',kst_day=excluded.kst_day,used=excluded.used,calls=0,pages=0,changes=0,missed=0,
    seq=NULL,coverage=NULL,period=NULL,error=NULL,elapsed_ms=NULL RETURNING used`);
  return stmt.bind(minute%1440,minute,latest.generation,day,day,minute).first();
}

export async function reserveCall(db,minute,limit) {
  const result=await db.prepare(`UPDATE collection_minute SET used=used+1,calls=calls+1
    WHERE minute=? AND minute=(SELECT MAX(minute) FROM collection_minute)
    AND result='running' AND used<? RETURNING calls`).bind(minute,limit).first();
  check(result,'BUDGET_OR_LEASE');
}
export async function failure(db,m,error){
  const code=error instanceof StatusError?error.code:'COLLECT_FAILED';
  await db.prepare(`UPDATE collection_minute SET result='failed',error=?,period=?,pages=?,changes=?,missed=?,elapsed_ms=?
    WHERE minute=? AND result='running'`).bind(code,m.period,m.pages,m.changes,m.missed,m.elapsed,m.minute).run();
  return code;
}
export async function publish(db,latest,m,changes,prepared,encoded) {
  const seq=latest.seq+1, slot=1+(seq-1)%32, key=columns[slot-1];
  const base=encoded?null:await readGroup(db,key,latest);
  const patches=prepared??columns.map(k=>changes[k]?.length?JSON.stringify(changes[k]):null);
  check(patches.length===32,'INVALID_PATCH');
  if(base&&patches[slot-1])base.apply(prepared?JSON.parse(patches[slot-1]):changes[key]);
  check(patches.reduce((n,p)=>n+(p?.length||0),0)<1940000,'PATCH_TOO_LARGE');
  // A stale lease, mixed release or unconsumed slot violates NOT NULL and rolls back the whole D1 batch.
  const guard=`CASE WHEN (SELECT MAX(seq) FROM status_patch)=?
    AND (SELECT MAX(minute) FROM collection_minute)=?
    AND EXISTS(SELECT 1 FROM collection_minute WHERE minute=? AND result='running' AND generation=?)
    AND (SELECT COUNT(*) FROM status_patch WHERE slot BETWEEN 1 AND 32 AND kind='BASE' AND generation=? AND seq>=?)=32
    THEN ? ELSE NULL END`;
  const delta=db.prepare(`INSERT OR REPLACE INTO status_patch(slot,kind,generation,seq,coverage,${fields})
    VALUES (?,'DELTA',${guard},?,?,${columns.map(()=>'?')})`)
    .bind(slotOf(seq),latest.seq,m.minute,m.minute,latest.generation,latest.generation,seq-64,latest.generation,seq,m.coverage,...patches);
  await db.batch([delta,
    db.prepare("UPDATE status_patch SET seq=?,coverage=?,payload=? WHERE slot=? AND generation=?")
      .bind(seq,m.coverage,encoded??base.encode(),slot,latest.generation),
    db.prepare(`UPDATE collection_minute SET result='ok',seq=?,coverage=?,period=?,pages=?,changes=?,missed=?,elapsed_ms=?
      WHERE minute=? AND result='running'`).bind(seq,m.coverage,m.period,m.pages,m.changes,m.missed,m.elapsed,m.minute)]);
  return seq;
}
export async function diagnostics(db,now=Date.now()){
  const state=await head(db);
  const last=await db.prepare('SELECT minute,result,error,calls,pages,changes,missed,elapsed_ms,used FROM collection_minute ORDER BY minute DESC LIMIT 1').first();
  const age=Math.floor(now/1000)-state.coverage;
  return {...state,coverageAt:new Date(state.coverage*1000).toISOString(),fresh:age>=0&&age<=600,last};
}

// Bound per isolate. Cached results are immutable for a generation and sequence.
export function batchReader(db,groups,now=Date.now,generation) {
  const memo=new Map();
  function load(keys,latest,wanted,rpc){
    const projected=groups.range&&groups.rangeGeneration===latest.generation?wanted:null;
    const cacheKey=column=>[latest.generation,latest.seq,column,projected?projected.get(column).join(','):''].join('/');
    // Retain this request's promises even when another slot is evicted.
    const hits=keys.map(k=>memo.get(cacheKey(k)));
    const missing=keys.filter((_,i)=>!hits[i]);
    if(!missing.length)return hits;
    const batch=readGroups(db,missing,latest,projected,groups,projected?rpc:null);
    let cursor=0;
    return keys.map((column,i)=>{
      if(hits[i])return hits[i];
      const key=cacheKey(column),index=cursor++;
      if(memo.size>=36)memo.delete(memo.keys().next().value);
      const task=batch.then(values=>values[index]);
      memo.set(key,task);
      task.catch(()=>{if(memo.get(key)===task)memo.delete(key)});
      return task;
    });
  }
  return async (ids,rpc)=>{
    check(ids.length>0&&ids.length<=96&&ids.every(validStationId)&&new Set(ids).size===ids.length,'INVALID_REQUEST',400);
    const wanted=new Map();
    for(const id of ids){
      const column=groups.column(id);
      check(columns.includes(column),'NOT_FOUND',404);
      if(!wanted.has(column))wanted.set(column,[]);
      wanted.get(column).push(id);
    }
    check(wanted.size<=8,'TOO_MANY_GROUPS',400);
    const latest=await head(db),age=Math.floor(now()/1000)-latest.coverage;
    check(!generation||generation===latest.generation,'GENERATION_MISMATCH');
    check(age>=-30&&age<=600,'COVERAGE_STALE');
    const loaded=await Promise.all(load([...wanted.keys()],latest,wanted,rpc));
    const stations=[...wanted.values()].flatMap((list,i)=>list.map(id=>loaded[i].station(id)));
    return {schemaVersion:1,kind:'group-status',generation:latest.generation,seq:latest.seq,
      statusCoverageAt:new Date(latest.coverage*1000).toISOString(),stations};
  };
}
