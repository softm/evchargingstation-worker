import test from 'node:test';
import assert from 'node:assert/strict';
import {compare,diagnoseFailure,guardCoverage} from '../scripts/compare-batch.mjs';
import {extendComparison} from '../scripts/gate.mjs';

const groups={column:()=> 'g01',accepts:()=>true};

test('a held status blocks later clean comparisons without hiding the original diagnosis',()=>{
  const match={ok:true,coverage:'2026-12-30T12:32:10Z'};
  const blocked=guardCoverage(match,0,1);
  assert.deepEqual(blocked,{ok:false,reason:'STATUS_CONFLICT',chargers:1});
  assert.equal(extendComparison({comparison:blocked,coverage:match.coverage}),null);
  const failure={ok:false,reason:'STATUS_CONFLICT',conflicts:{againstPrevious:{chargers:1}}};
  assert.equal(guardCoverage(failure,0,1),failure);
  assert.equal(guardCoverage(match,0,0),match);
});

test('an unresolved inventory reversal invalidates even a matching delta',()=>{
  const match={ok:true,coverage:'2026-12-30T09:35:22Z'};
  const blocked=guardCoverage(match,9367);
  assert.deepEqual(blocked,{ok:false,reason:'STATUS_REGRESSION',chargers:9367});
  assert.equal(extendComparison({comparison:blocked,coverage:match.coverage}),null);
  assert.equal(guardCoverage(match,0),match);
  const failed={ok:false,reason:'STATUS_CONFLICT',conflicts:{chargers:1}};
  assert.equal(guardCoverage(failed,1),failed);
});
const station='ANON_STATION',charger='ANON_CHARGER';
const changed='2026-12-28T15:44:10Z';
const baseline=(id=charger,code='2')=>[station,id,code,changed,'2026-12-28T15:44:39Z'];
const change=(stat='3',id=charger,observedAt='2026-12-28T15:49:56Z',statUpdDt='20261229004410')=>
  ({statId:station,chgerId:id,busiId:'PRIVATE_OPERATOR',stat,observedAt,statUpdDt});
function failure(input,before=[baseline()]){
  const data={input,before,completed:'2026-12-28T15:50:00Z',expected:[]};
  let error;
  try {compare(data,groups)} catch(e){error=e}
  assert.equal(error?.code,'STATUS_CONFLICT');
  const result=diagnoseFailure(error,data);
  assert.equal(result.ok,false);
  assert.equal(result.reason,'STATUS_CONFLICT');
  assert.doesNotMatch(JSON.stringify(result),/ANON|PRIVATE|2026|15:|raw/);
  return result;
}

test('52329874938: same change time, later observation, 2 to 3 resets comparison',()=>{
  const result=failure([change()]);
  assert.equal(result.duplicates,0);
  assert.equal(result.conflicts.withinBatch.chargers,0);
  assert.deepEqual(result.conflicts.againstPrevious,{chargers:1,directions:{'2->3':1},
    observedGapSeconds:{count:1,min:317,max:317,unknown:0}});
  assert.equal(extendComparison({comparison:result,coverage:changed},{comparisonSince:changed}),null);
});

test('conflicting rows within the batch count once, even with additional reports',()=>{
  const result=failure([change('3',charger,'2026-12-28T15:49:51Z'),change('2'),change('3')]);
  assert.equal(result.duplicates,2);
  assert.deepEqual(result.conflicts.withinBatch,{chargers:1,directions:{'3->2':1},
    observedGapSeconds:{count:1,min:5,max:5,unknown:0}});
  assert.equal(result.conflicts.againstPrevious.chargers,0);
});

test('scan past first failure, use latest change per charger and ignore stale or unchanged states',()=>{
  const input=[change(),change('2','B','2026-12-28T15:44:39Z'),change('3','C'),change('2','C'),
    change('2','D'),change('3','E',undefined,'20261229004409'),
    change('3','F'),change('2','F',undefined,'20261229004411')];
  const {withinBatch,againstPrevious}=failure(input,[baseline(),baseline('B','3'),
    ...['C','D','E','F'].map(id=>baseline(id))]).conflicts;
  assert.equal(withinBatch.chargers,1);
  assert.deepEqual(againstPrevious,{chargers:2,directions:{'2->3':1,'3->2':1},
    observedGapSeconds:{count:2,min:0,max:317,unknown:0}});
});

test('unavailable observation is never replaced with the batch completion time',()=>{
  const row=change();delete row.observedAt;
  const result=failure([row]);
  assert.deepEqual(result.conflicts.againstPrevious.observedGapSeconds,
    {count:0,min:null,max:null,unknown:1});
});

test('no personal or invalid fields in diagnostics and other errors retain original format',()=>{
  const input=[change(),change('PRIVATE_STATUS','B')];
  const result=failure([change('2'),...input],[baseline(),baseline('B')]);
  assert.equal(result.conflicts.againstPrevious.chargers,0);
  assert.deepEqual(diagnoseFailure(new Error('PRIVATE'),{input}),{
    ok:false,reason:'REPLAY_FAILED',rows:2,unique:2,duplicates:0});
  const broken=diagnoseFailure({code:'STATUS_CONFLICT'},{input,before:[null]});
  assert.equal(broken.diagnosticsUnavailable,true);
  assert.equal(broken.ok,false);
});
