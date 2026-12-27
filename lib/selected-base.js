import {check,columns,openGroup} from './patch.js';
// Projection offsets come only from the validated, immutable build, never request text.
// Fetch complete Base64 quartets. Discard the prefix/suffix shared with neighbours.
export async function selectBases(db,keys,latest,wanted,groups){
  const selectors=keys.map(column=>{
    const ids=wanted.get(column).slice().sort();
    const spans=ids.map(id=>groups.range(id));
    const width=spans[0].width,slot=columns.indexOf(column)+1;
    check(slot>0&&spans.every(s=>s.width===width&&s.size>0),'INVALID_RANGE');
    const parts=[];
    for(const s of spans){
      const last=parts.at(-1);
      if(last&&last.start+last.size===s.start)last.size+=s.size;
      else parts.push(s);
    }
    const fields=parts.map(p=>{
      const off=Math.floor(p.start/3)*4;
      p.chars=Math.ceil((p.start%3+p.size)/3)*4;
      return 'CAST(substr(CAST(payload AS BLOB),'+(off+1)+','+p.chars+') AS TEXT)';
    });
    const sql="SELECT slot,seq,"+fields.join('||')+" AS data FROM status_patch WHERE slot="+slot+" AND kind='BASE' AND generation=?";
    return {sql,column,parts,width,ids:new Set(ids),slot};
  });
  // D1 permits five compound terms. Two bounded queries cover up to eight groups.
  const queries=[];
  for(let i=0;i<selectors.length;i+=4){
    const slice=selectors.slice(i,i+4);
    queries.push(db.prepare(slice.map(x=>x.sql).join(' UNION ALL ')).bind(...slice.map(()=>latest.generation)).all());
  }
  const results=(await Promise.all(queries)).flatMap(q=>q.results);
  check(results.length===keys.length,'RELOAD_REQUIRED');
  return selectors.map(({column,parts,width,ids,slot})=>{
    const row=results.find(r=>r.slot===slot);
    check(row&&row.seq<=latest.seq&&latest.seq-row.seq<=64,'RELOAD_REQUIRED');
    let pos=0,raw=String.fromCharCode(width);
    for(const p of parts){
      const fragment=atob(row.data.slice(pos,pos+p.chars));
      pos+=p.chars;
      raw+=fragment.slice(p.start%3,p.start%3+p.size);
    }
    check(pos===row.data.length,'INVALID_RANGE');
    const group=openGroup(btoa(raw));
    return {column,seq:row.seq,group,ids};
  });
}
