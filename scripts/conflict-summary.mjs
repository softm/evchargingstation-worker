// Post-failure diagnostics only. No keys, timestamps or provider strings leave this function.
import {seconds,validStatus} from '../lib/patch.js';
import {validStationId} from '../lib/station-groups.js';
import {sourceTime} from '../lib/status-service.js';

function bucket(){
  return {chargers:0,directions:{},observedGapSeconds:{count:0,min:null,max:null,unknown:0}};
}

function add(bucket,from,to){
  bucket.chargers++;
  const direction=from.code+'->'+to.code;
  bucket.directions[direction]=(bucket.directions[direction]??0)+1;
  const gap=bucket.observedGapSeconds;
  if(!Number.isFinite(from.seen)||!Number.isFinite(to.seen)){
    gap.unknown++;
    return;
  }
  const delta=to.seen-from.seen;
  gap.count++;
  gap.min=gap.min===null?delta:Math.min(gap.min,delta);
  gap.max=gap.max===null?delta:Math.max(gap.max,delta);
}

function key(id,cid){
  return validStationId(id)&&validStationId(cid)?id+'\0'+cid:null;
}
const observed=value=>typeof value==='string'?seconds(value):NaN;

// Count each charger once. An ambiguous batch has no single update to apply
// against the baseline, so its first conflicting pair takes precedence.
export function conflictSummary(data){
  const withinBatch=bucket(),againstPrevious=bucket();
  const pending=new Map(),ambiguous=new Set();
  for(const row of data.input){
    const id=key(row.statId,row.chgerId);
    if(!id||ambiguous.has(id))continue;
    const next={code:String(row.stat),stamp:seconds(sourceTime(row.statUpdDt)),seen:observed(row.observedAt)};
    if(!validStatus(next.code)||!Number.isFinite(next.stamp))continue;
    const prior=pending.get(id);
    if(!prior||prior.stamp<next.stamp)pending.set(id,next);
    else if(prior.stamp===next.stamp&&prior.code!==next.code){
      add(withinBatch,prior,next);
      ambiguous.add(id);
      pending.delete(id);
    }
  }
  for(const [station,charger,code,changed,seen] of data.before){
    const id=key(station,charger);
    const next=pending.get(id);
    if(!next||!validStatus(code)||code===next.code||observed(changed)!==next.stamp)continue;
    add(againstPrevious,{code,seen:observed(seen)},next);
    pending.delete(id);
  }
  return {withinBatch,againstPrevious};
}
