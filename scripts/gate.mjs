import assert from 'node:assert/strict';

export function checkTransition(env){
  const number=key=>{
    const n=Number(env[key]);
    assert(Number.isFinite(n)&&n>0,key+' must be measured or confirmed');
    return n;
  };
  assert.equal(env.EV_STATUS_OWNER,'hold','Pause the old change feed first');
  assert.equal(env.EV_COMPARISON_RESULT,'pass','24h source comparison has not passed');
  assert(number('EV_COMPARISON_HOURS')>=24,'24h comparison required');
  assert(number('EV_CLOUD_PEAK_CPU_MS')<=10,'Free worker CPU exceeded');
  assert(number('EV_ACCOUNT_READS_DAILY')<5000000&&number('EV_ACCOUNT_WRITES_DAILY')<100000,'D1 allocation exceeded');
  const budget=number('EV_STATUS_DAY_BUDGET');
  const reserve=number('MAX_API_CALLS_PER_DAY');
  assert(Number.isSafeInteger(budget)&&budget>=1440&&Number.isSafeInteger(reserve)&&budget+reserve<=number('EV_STATUS_APPROVED_DAILY'),'Check status quota and reserve');
  assert(number('EV_INFO_APPROVED_DAILY')>=reserve+number('EV_DIRECT_RESERVE'),'Direct lookup headroom missing');
  return budget;
}

export function verifyReceipts(receipts){
  assert(receipts.length>=3,'Three completed scheduled collections are required');
  let prior;
  for(const row of receipts.slice(-3)){
    assert(row.event==='schedule'&&row.outcome==='success'&&row.published===true&&row.originCalls>0&&
      Number.isSafeInteger(row.used)&&row.used>=row.originCalls&&/^\d{4}-\d{2}-\d{2}$/.test(row.day)&&
      Number.isFinite(Date.parse(row.coverage)),'Missing published scheduled collection');
    if(prior){
      assert(row.run!==prior.run&&Date.parse(row.coverage)>Date.parse(prior.coverage),'Missing progress');
      assert(row.day>prior.day||(row.day===prior.day&&row.used>=prior.used+row.originCalls),'KST ledger moved backwards');
    }
    prior=row;
  }
}

export function extendComparison(row,prior){
  if(!row.comparison?.ok||row.comparison.coverage!==row.coverage)return null;
  const gap=Date.parse(row.coverage)-Date.parse(prior?.coverage);
  return prior?.comparisonSince && gap>0 && gap<=600000 ? prior.comparisonSince : row.coverage;
}

export function requireDay(rows){
  verifyReceipts(rows);
  const last=rows.at(-1);
  assert(last.comparison?.ok&&Date.parse(last.coverage)-Date.parse(last.comparisonSince)>=86400000,
    'A real day of same-input comparisons is still missing');
}
