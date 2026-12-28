import {test} from 'node:test';
import assert from 'node:assert/strict';
import {checkTransition,verifyReceipts} from '../scripts/gate.mjs';
const sample={EV_STATUS_OWNER:'hold',EV_COMPARISON_RESULT:'pass',EV_COMPARISON_HOURS:'24',EV_CLOUD_PEAK_CPU_MS:'9',
 EV_ACCOUNT_READS_DAILY:'10000',EV_ACCOUNT_WRITES_DAILY:'24000',EV_STATUS_DAY_BUDGET:'2000',MAX_API_CALLS_PER_DAY:'1000',
 EV_STATUS_APPROVED_DAILY:'3100',EV_INFO_APPROVED_DAILY:'3000',EV_DIRECT_RESERVE:'1500'};
test('free-plan activation requires observed limits, published successes and a single owner',()=>{
  assert.equal(checkTransition(sample),2000);
  for(const [key,value] of Object.entries({EV_STATUS_OWNER:'actions',EV_CLOUD_PEAK_CPU_MS:'11',EV_COMPARISON_HOURS:'23',
      EV_COMPARISON_RESULT:'unknown',EV_ACCOUNT_READS_DAILY:'5000001',EV_STATUS_APPROVED_DAILY:'2000',EV_STATUS_DAY_BUDGET:'1439',EV_INFO_APPROVED_DAILY:''})){
    assert.throws(()=>checkTransition({...sample,[key]:value}));
  }
});
test('three actual scheduled runs, KST rollover and ledger regression',()=>{
  const runs=[1,2,3].map((n,i)=>({event:'schedule',outcome:'success',published:true,run:String(n),originCalls:2,used:n*2,
    day:'2026-12-27',coverage:new Date(Date.UTC(2026,11,27,14,45+i*5)).toISOString()}));
  verifyReceipts(runs);
  assert.throws(()=>verifyReceipts(runs.slice(1)));
  for(const patch of [{published:false},{event:'push'},{originCalls:0},{used:3},{coverage:runs[1].coverage}]){
    assert.throws(()=>verifyReceipts([...runs.slice(0,2),{...runs[2],...patch}]));
  }
  verifyReceipts([...runs.slice(0,2),{...runs[2],day:'2026-12-28',used:2,coverage:'2026-12-27T15:01:00Z'}]);
});
import {compare,replayFailure} from '../scripts/compare-batch.mjs';
import {requireDay,extendComparison} from '../scripts/gate.mjs';
test('identical input comparison detects state drift without contacting the provider',()=>{
  const groups={column:()=> 'g01',accepts:()=>true};
  const at='2026-12-27T15:00:00Z',before='2026-12-27T14:58:00Z';
  const data={input:[{statId:'S1',chgerId:'01',stat:'3',statUpdDt:'20261228000000'}],coverage:at,completed:at,
    before:[['S1','01','2',before,before]],expected:[['S1','01','3',at,at]]};
  assert.equal(compare(data,groups).changes,1);
  data.expected[0][2]='2';
  assert.throws(()=>compare(data,groups),err=>replayFailure(err,data).reason==='STATUS_MISMATCH');
  data.input.push({...data.input[0],stat:'2'});
  assert.throws(()=>compare(data,groups),err=>{
    assert.deepEqual(replayFailure(err,data),{ok:false,reason:'STATUS_CONFLICT',rows:2,unique:1,duplicates:1});
    return true;
  });
  assert.deepEqual(replayFailure({code:'SECRET',message:'SECRET'}),{ok:false,reason:'REPLAY_FAILED',rows:0,unique:0,duplicates:0});
});
test('comparison gate needs 24h of continuous real input, resets at gaps and disagreements',()=>{
  const rows=[];
  for(let i=0;i<=288;i++){
    const coverage=new Date(Date.UTC(2026,11,27,15,i*5)).toISOString();
    const item={event:'schedule',outcome:'success',published:true,day:coverage.slice(0,10),originCalls:1,
      run:i,used:i+1,comparison:{ok:true,coverage},coverage};
    item.comparisonSince=extendComparison(item,rows.at(-1));
    rows.push(item);
  }
  assert.throws(()=>requireDay(rows.slice(0,-1)));
  requireDay(rows);
  assert.equal(extendComparison(rows.at(-1),rows[0]),rows.at(-1).coverage);
  assert.equal(extendComparison({...rows.at(-1),comparison:{ok:false}},rows.at(-2)),null);
});
test('merge comparisons start the clock but cannot replace any of the three scheduled confirmations',()=>{
  const rows=[];
  for(const [i,event] of ['push','schedule','schedule','schedule'].entries()){
    const coverage=new Date(Date.UTC(2026,11,28,1,i*5)).toISOString();
    const row={event,outcome:'success',published:true,day:'2026-12-28',run:String(i),originCalls:1,used:71+i,
      comparison:{ok:true,coverage},coverage};
    row.comparisonSince=extendComparison(row,rows.at(-1));rows.push(row);
    assert.equal(row.comparisonSince,rows[0].coverage);
  }
  assert.throws(()=>verifyReceipts(rows.slice(0,3)));
  verifyReceipts(rows);
  assert.throws(()=>requireDay(rows));
});
