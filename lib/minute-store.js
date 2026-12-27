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
export async function readGroup(db,column,latest) {
  const slot=columns.indexOf(column)+1;
  check(slot>0,'INVALID_GROUP',400);
  const row=await db.prepare("SELECT seq,payload FROM status_patch WHERE slot=? AND generation=? AND kind='BASE'")
    .bind(slot,latest.generation).first();
  check(row && row.seq<=latest.seq && latest.seq-row.seq<=64,'RELOAD_REQUIRED');
  const group=openGroup(row.payload);
  if(row.seq===latest.seq)return group;
  // Column names are selected from the closed server-side list above.
  const slots=Array.from({length:latest.seq-row.seq},(_,i)=>slotOf(row.seq+i+1));
  const stmt=db.prepare('SELECT seq,'+column+" AS changeset FROM status_patch WHERE kind='DELTA' AND seq<=?1 AND seq>?2 AND generation=?3 AND slot IN ("+slots.join(',')+') ORDER BY seq');
  const {results}=await stmt.bind(latest.seq,row.seq,latest.generation).all();
  check(results.length===slots.length,'PATCH_GAP');
  for(const patch of results) {
    check(patch.seq===++row.seq,'PATCH_GAP');
    if(patch.changeset)group.apply(JSON.parse(patch.changeset));
  }
  return group;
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
export async function publish(db,latest,m,changes) {
  const seq=latest.seq+1, slot=1+(seq-1)%32, key=columns[slot-1];
  const base=await readGroup(db,key,latest);
  base.apply(changes[key]||[]);
  const patches=columns.map(k=>changes[k]?.length?JSON.stringify(changes[k]):null);
  check(patches.reduce((n,p)=>n+(p?.length||0),0)<1940000,'PATCH_TOO_LARGE');
  // A stale lease, mixed release or unconsumed slot violates NOT NULL and rolls back the whole D1 batch.
  const guard=`CASE WHEN (SELECT MAX(seq) FROM status_patch)=?
    AND (SELECT MAX(minute) FROM collection_minute)=?
    AND EXISTS(SELECT 1 FROM collection_minute WHERE minute=? AND result='running' AND generation=?)
    AND (SELECT COUNT(*) FROM status_patch WHERE kind='BASE' AND generation=? AND seq>=?)=32
    THEN ? ELSE NULL END`;
  const delta=db.prepare(`INSERT OR REPLACE INTO status_patch(slot,kind,generation,seq,coverage,${fields})
    VALUES (?,'DELTA',${guard},?,?,${columns.map(()=>'?')})`)
    .bind(slotOf(seq),latest.seq,m.minute,m.minute,latest.generation,latest.generation,seq-64,latest.generation,seq,m.coverage,...patches);
  await db.batch([delta,
    db.prepare("UPDATE status_patch SET seq=?,coverage=?,payload=? WHERE slot=? AND generation=?")
      .bind(seq,m.coverage,base.encode(),slot,latest.generation),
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
  function load(column,latest){
    const key=[latest.generation,latest.seq,column].join('/');
    if(!memo.has(key)){
      if(memo.size>=36)memo.delete(memo.keys().next().value);
      const task=readGroup(db,column,latest);
      memo.set(key,task);
      task.catch(()=>memo.delete(key));
    }
    return memo.get(key);
  }
  return async ids=>{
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
    const stations=(await Promise.all([...wanted].map(async ([column,list])=>{
      const group=await load(column,latest);
      return list.map(id=>group.station(id));
    }))).flat();
    return {schemaVersion:1,kind:'group-status',generation:latest.generation,seq:latest.seq,
      statusCoverageAt:new Date(latest.coverage*1000).toISOString(),stations};
  };
}
