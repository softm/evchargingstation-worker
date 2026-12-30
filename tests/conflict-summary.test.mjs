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
test('full recovery counts every mismatch, including a change older than an undated observation',()=>{
  const seen='2026-12-28T15:45:00Z';
  const ids=['01','02','03','04'];
  const data={completed:seen,input:ids.map(id=>change('2',id)),
    before:[[station,'01','9',null,seen],...ids.slice(1).map(id=>baseline(id))],
    expected:[baseline('01'),baseline('02','3'),[station,'03','2',seen,seen],baseline('04')]};
  assert.throws(()=>compare(data,groups),error=>{
    const report=diagnoseFailure(error,data);
    assert.equal(report.reason,'STATUS_MISMATCH');
    assert.equal(report.ok,false);
    assert.equal(report.rows,4);
    assert.deepEqual(report.mismatches,{chargers:3,statusOnly:1,timeOnly:1,both:1,
      missingProjection:0,noSourceTimeBefore:1,sourceBeforeObservation:1});
    assert.equal(extendComparison({coverage:seen,comparison:report}),null);
    assert.doesNotMatch(JSON.stringify(report),/ANON|PRIVATE|2026/);
    return true;
  });
});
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

test('734: a later observation confirms three previously undated identical codes',()=>{
  const seen='2026-12-28T15:45:00Z', completed='2026-12-28T15:49:56Z';
  const ids=['01','02','03'];
  const data={completed,input:ids.map(id=>change('9',id)),
    before:ids.map(id=>[station,id,'9',null,seen]),
    expected:ids.map(id=>[station,id,'9',changed,completed])};
  assert.equal(compare(data,groups).ok,true);
  // A wrong timestamp, even on an otherwise identical row, must still fail.
  data.expected[0][3]='2026-12-28T15:44:11Z';
  assert.throws(()=>compare(data,groups),error=>{
    const result=diagnoseFailure(error,data);
    assert.equal(result.reason,'STATUS_MISMATCH');
    assert.equal(result.mismatches.timeOnly,1);
    return true;
  });
});

test('historical metadata cannot refresh a charger, undo a status or hide a conflict',async()=>{
  const {pack,openGroup}=await import('../lib/patch.js');
  let group=openGroup(pack([[station,charger,'11','9',0,100]]));
  const apply=(code,at,seen)=>group.apply([[station,charger,code,at,seen]]);
  const row=()=>group.station(station).chargers[0];
  apply('9',80,100);
  apply('2',80,101);
  assert.equal(row().statusChangedAt,null);
  apply('9',80,101);
  group=openGroup(group.encode());
  assert.equal(row().status,'9');
  assert.equal(row().statusChangedAt,new Date(80000).toISOString());
  assert.equal(row().observedAt,new Date(100000).toISOString());
  apply('2',79,102);
  assert.equal(row().status,'9');
  assert.throws(()=>apply('2',80,103),{code:'STATUS_CONFLICT'});
});
