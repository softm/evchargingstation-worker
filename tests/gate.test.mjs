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
