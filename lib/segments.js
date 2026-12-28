import {openGroup,columns,check} from './patch.js';

// Compact a BASE in bounded station-aligned pieces. The existing BASE remains
// authoritative until every part succeeds and the lease is checked by publish.
export async function compactSegment(db,latest,slot,start,size,previous,blocks) {
  const off=Math.floor(start/3)*4,chars=Math.ceil((start%3+size)/3)*4;
  const row=await db.prepare("SELECT seq,CAST(substr(CAST(payload AS BLOB),?,?) AS TEXT) AS data FROM status_patch WHERE kind='BASE' AND slot=? AND generation=?")
    .bind(off+1,chars,slot,latest.generation).first();
  check(row&&row.seq===previous&&row.data.length===chars,'RELOAD_REQUIRED');
  const raw=atob(row.data).slice(start%3,start%3+size);
  const group=openGroup(btoa(String.fromCharCode(blocks.width)+raw));
  group.apply(blocks.changes);
  return atob(group.encode()).slice(1);
}
export async function compact(db,groups,latest,slot,newest,segment) {
  const key=columns[slot-1];
  const row=await db.prepare("SELECT seq,substr(payload,1,4) AS prefix,length(payload) AS length,substr(payload,-2) AS suffix FROM status_patch WHERE kind='BASE' AND slot=? AND generation=?")
    .bind(slot,latest.generation).first();
  check(row&&row.seq<=latest.seq&&latest.seq-row.seq<=64&&groups.rangeGeneration===latest.generation,'RELOAD_REQUIRED');
  const width=atob(row.prefix).charCodeAt(0),stride=width+11;
  const rawSize=row.length/4*3-(row.suffix==='=='?2:row.suffix.endsWith('=')?1:0);
  const count=(rawSize-1)/stride;
  check(Number.isInteger(count)&&count>0&&width>0&&width<=81,'INVALID_BASE');
  const unit=Math.ceil(count/4)*stride;
  const portions=Array.from({length:Math.ceil((rawSize-1)/unit)},()=>[]);
  function add(patch){
    if(!patch)return;
    for(const change of JSON.parse(patch)){
      const index=groups.record(change[0],change[1]);
      check(index!==null&&index<count,'NEW_CHARGER');
      portions[Math.floor(index*stride/unit)].push(change);
    }
  }
  let n=row.seq+1;
  while(n<=latest.seq){
    const lo=33+(n-1)%64,hi=Math.min(lo+latest.seq-n,lo+15,96);
    const {results}=await db.prepare("SELECT seq,"+key+" AS data FROM status_patch NOT INDEXED WHERE slot BETWEEN ? AND ? AND generation=? AND kind='DELTA' ORDER BY slot")
      .bind(lo,hi,latest.generation).all();
    check(results.length===hi-lo+1,'PATCH_GAP');
    for(const patch of results){
      check(patch.seq===n,'PATCH_GAP');
      add(patch.data);n++;
    }
  }
  add(newest);
  const pieces=await Promise.all(portions.map((changes,i)=>{
    const start=1+i*unit,size=Math.min(unit,rawSize-start);
    return segment(latest,slot,start,size,row.seq,{width,changes});
  }));
  const raw=String.fromCharCode(width)+pieces.join('');
  check(raw.length===rawSize,'INVALID_BASE');
  return btoa(raw);
}
