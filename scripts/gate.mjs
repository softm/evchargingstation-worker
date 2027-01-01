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

// Keep the existing cache array readable. Only the latest publication is
// needed for comparison continuity, even if it came from a dispatch.
const scheduled = rows => rows.filter(row=>row.event==='schedule').slice(-3);

// The public byte check must match the local artifact before confirmation.
// A past outage is reported, but should never block its fresh replacement.
export function checkCycle(manifest, previous, now=Date.now()){
  const covered=Date.parse(manifest.statusCoverageAt);
  const ageMs=now-covered;
  assert.equal(manifest.mode,'snapshot');
  assert.equal(manifest.freshnessThresholdSeconds,600);
  assert(ageMs>=0 && ageMs<600000,'Invalid or expired EV coverage');
  assert(Array.isArray(manifest.regions) && manifest.regions.length>0);
  assert.equal(new Set(manifest.regions.map(r=>r.code)).size,manifest.regions.length);
  for(const [key,total] of [['stationCount','totalStations'],['chargerCount','totalChargers']]){
    assert(manifest.regions.every(r=>Number.isSafeInteger(r[key]) && r[key]>0));
    assert.equal(manifest.regions.reduce((sum,r)=>sum+r[key],0),manifest[total],total);
  }
  const last=previous?.published===true ? Date.parse(previous.coverage) : null;
  const gapMs=last===null ? null : covered-last;
  assert(gapMs===null || gapMs>0,'EV coverage did not advance');
  return {coverage:manifest.statusCoverageAt,ageMs,gapMs,
    previousExpired:last===null ? null : now-last>=600000,
    stations:manifest.totalStations,chargers:manifest.totalChargers};
}

// Measure the last *confirmed* data seen until the replacement is verified.
// Do not use the private collection cache, the Actions result or the comparison
// gate as proof of publication. Log only bounded counters, never station data.
export function freshness(row, previous, verifiedMs, revision, expiredManifestAgeMs){
  const coverage=Date.parse(row.coverage);
  if(row.published!==true || row.outcome!=='success' || !(row.originCalls>0) ||
     !Number.isFinite(coverage) || !Number.isSafeInteger(verifiedMs) || verifiedMs<coverage ||
     verifiedMs-coverage>=600000 || !revision) return null;
  const prior=previous?.freshness;
  const last=Date.parse(previous?.coverage);
  const comparable=previous?.published===true && previous.outcome==='success' &&
    previous.run!==row.run && last<coverage && prior?.revision===revision &&
    Number.isSafeInteger(prior.since) && prior.since<=prior.verifiedMs &&
    last<=prior.verifiedMs && prior.verifiedMs<verifiedMs &&
    Number.isSafeInteger(prior.count) && prior.count>0;
  const ageMs=comparable ? verifiedMs-last : null;
  const publicExpired=expiredManifestAgeMs!==undefined;
  if(publicExpired) assert(Number.isSafeInteger(expiredManifestAgeMs) && expiredManifestAgeMs>=600000,
    'Invalid expired public manifest age');
  const continuous=comparable && ageMs<600000 && !publicExpired;
  const since=continuous ? prior.since : verifiedMs;
  return {revision, verifiedMs, since, elapsedMs:verifiedMs-since,
    count:continuous ? prior.count+1 : 1,
    gapMs:comparable ? coverage-last : null, ageMs,
    maxGapMs:continuous ? Math.max(prior.maxGapMs,coverage-last) : 0,
    maxAgeMs:continuous ? Math.max(prior.maxAgeMs,ageMs) : 0,
    ...(publicExpired ? {expiredManifestAgeMs} : {}),
    expired:publicExpired || (comparable && !continuous)};
}

export function retainReceipts(rows,row,verifiedMs=Date.now()){
  if(process.env.GITHUB_JOB==='deploy' && process.env.GITHUB_RUN_ID===row.run){
    const age=process.env.EV_EXPIRED_MANIFEST_AGE_MS;
    const summary=freshness(row,rows.at(-1),verifiedMs,process.env.GITHUB_SHA,
      age===undefined ? undefined : Number(age));
    assert(summary,'Unverified EV publication');
    console.log('EV verified freshness',JSON.stringify(summary));
    row={...row,freshness:summary};
  }
  const recent=scheduled([...rows.filter(x=>x.run!==row.run),row]);
  return row.event==='schedule' ? recent : [...recent,row];
}

export function verifyReceipts(rows){
  const receipts=scheduled(rows);
  assert(receipts.length>=3,'Three completed scheduled collections are required');
  let prior;
  assert.equal(new Set(receipts.map(row=>row.run)).size,3,'Duplicate scheduled run');
  for(const row of receipts){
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
