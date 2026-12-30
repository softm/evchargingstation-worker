// No network. Replay the very same rows processed by Python into the Worker
// codec. Compare every touched ID, including unchanged and late reports.
import {readFileSync,writeFileSync,existsSync,rmSync} from 'node:fs';
import {pathToFileURL} from 'node:url';
import assert from 'node:assert/strict';
import {changesByGroup} from '../lib/collect-minute.js';
import {pack,openGroup,seconds} from '../lib/patch.js';
import {stationGroups} from '../lib/station-groups.js';
import {conflictSummary} from './conflict-summary.mjs';
import {chargerIndex} from '../lib/charger-index.js';

// Only bounded error categories and counts may leave the private replay.
const safeCodes=new Set(['INVALID_CHANGE','MAPPING_REQUIRED','STATUS_CONFLICT','INVALID_PATCH',
  'DUPLICATE_CHARGER','BASE_TOO_LARGE','INVALID_BASE','NEW_CHARGER','NOT_FOUND']);
const reasons=new Map([['Status mismatch','STATUS_MISMATCH'],['Coverage mismatch','COVERAGE_MISMATCH'],
  ['Row count mismatch','ROW_COUNT_MISMATCH'],['Mapping mismatch','MAPPING_REQUIRED']]);
export function replayFailure(error,data){
  const reason=safeCodes.has(error?.code)?error.code:reasons.get(error?.message)||'REPLAY_FAILED';
  const rows=Array.isArray(data?.input)?data.input:[];
  const unique=new Set(rows.map(r=>JSON.stringify([r?.statId,r?.chgerId]))).size;
  return {ok:false,reason,rows:rows.length,unique,duplicates:rows.length-unique};
}

// Preserve the compact replayFailure contract. Only the collection receipt
// needs the additional aggregate diagnostics.
export function diagnoseFailure(error,data){
  const failure=replayFailure(error,data);
  if(failure.reason==='STATUS_MISMATCH' && error instanceof Mismatch)
    failure.mismatches=error.counts;
  if(failure.reason==='STATUS_CONFLICT'&&Array.isArray(data?.before)){
    try { failure.conflicts=conflictSummary(data); }
    catch { failure.diagnosticsUnavailable=true; }
  }
  return failure;
}
// Count the full failed replay before its private input is removed.
// Keep counts separate from the total number of input rows.
class Mismatch extends Error {
  constructor(counts){
    super('Status mismatch');
    this.counts=counts;
  }
}
export function guardCoverage(result,regressed,conflicts){
  if(!result.ok)return result;
  if(conflicts)return {ok:false,reason:'STATUS_CONFLICT',chargers:conflicts};
  if(!regressed)return result;
  return {ok:false,reason:'STATUS_REGRESSION',chargers:regressed};
}
export function compare(input,groups){
  const sets=new Map(),out=new Map();
  const m={changes:0,missed:0};
  const updates=changesByGroup(input.input,groups,seconds(input.completed),m);
  for(const [id,cid,status,at,observed] of input.before){
    const key=groups.column(id);
    assert(key&&groups.accepts(id,cid),'Mapping mismatch');
    if(!sets.has(key))sets.set(key,[]);
    sets.get(key).push([id,cid,'00',status,at?seconds(at):0,seconds(observed)]);
  }
  for(const [key,rows] of sets){
    const current=openGroup(pack(rows));
    current.apply(updates[key]||[]);
    out.set(key,openGroup(current.encode()));
  }
  assert(input.expected.length===input.before.length,'Row count mismatch');
  assert(input.expected.length===m.changes,'Row count mismatch');
  const counts={chargers:0,statusOnly:0,timeOnly:0,both:0,missingProjection:0,
                noSourceTimeBefore:0,sourceBeforeObservation:0};
  const prior=new Map(input.before.map(row=>[row[0]+'\0'+row[1],row]));
  for(const [id,cid,status,at] of input.expected){
    const projected=out.get(groups.column(id)).station(id).chargers.find(x=>x.id===cid);
    const codeOK=projected?.status===status;
    const timeOK=seconds(projected?.statusChangedAt)===seconds(at);
    if(projected && codeOK && timeOK)continue;
    counts.chargers++;
    if(!projected)counts.missingProjection++;
    else if(codeOK)counts.timeOnly++;
    else if(timeOK)counts.statusOnly++;
    else counts.both++;
    const old=prior.get(id+'\0'+cid);
    if(old && !old[3]){
      counts.noSourceTimeBefore++;
      if(seconds(at)<seconds(old[4]))counts.sourceBeforeObservation++;
    }
  }
  if(counts.chargers)throw new Mismatch(counts);
  return {ok:true,groups:out.size,changes:m.changes,coverage:input.coverage};
}
if(process.argv[1]&&import.meta.url===pathToFileURL(process.argv[1]).href){
  const path='.cache/ev-comparison-input.json';
  const read=p=>JSON.parse(readFileSync(p,'utf8'));
  const bin=n=>Uint8Array.from(readFileSync('.compiled/'+n+'.bin')).buffer;
  const candidate=read('.cache/ev-candidate.json');
  let data;
  try{
    if(!existsSync(path))candidate.comparison={ok:false,reason:'NO_DELTA'};
    else{
      const groups=chargerIndex(stationGroups(bin('station-groups')),bin('charger-ids'));
      data=read(path);
      assert(data.coverage===candidate.coverage,'Coverage mismatch');
      candidate.comparison=guardCoverage(compare(data,groups),candidate.statusRegressions,candidate.statusConflicts);
    }
  }catch(error){
    candidate.comparison=diagnoseFailure(error,data);
  }finally{
    rmSync(path,{force:true});
    writeFileSync('.cache/ev-candidate.json',JSON.stringify(candidate));
  }
  console.log(JSON.stringify(candidate.comparison));
  if(!candidate.comparison.ok)console.log('::warning::Comparison window restarted. Existing feed remains authoritative.');
}
