import test from 'node:test';
import assert from 'node:assert/strict';
import {checkCycle} from '../scripts/gate.mjs';

const manifest={mode:'snapshot',statusCoverageAt:'2027-01-01T00:05:00Z',freshnessThresholdSeconds:600,
  regions:[{code:'11',stationCount:1,chargerCount:2},{code:'41',stationCount:2,chargerCount:5}],
  totalStations:3,totalChargers:7};
const now=Date.parse(manifest.statusCoverageAt);
const prior={published:true,coverage:'2027-01-01T00:00:00Z'};

test('measure every verified replacement, including a fresh recovery after expiry',()=>{
  assert.deepEqual(checkCycle(manifest,prior,now+120000),{
    coverage:manifest.statusCoverageAt,ageMs:120000,gapMs:300000,previousExpired:false,stations:3,chargers:7});
  assert.equal(checkCycle(manifest,prior,now+300000).previousExpired,true);
  assert.equal(checkCycle(manifest,null,now+599999).gapMs,null);
});
test('never confirm future, expired, duplicated or regressing coverage',()=>{
  for(const time of [now-1,now+600000,NaN]) assert.throws(()=>checkCycle(manifest,prior,time));
  for(const coverage of [manifest.statusCoverageAt,'2027-01-01T00:06:00Z','invalid'])
    assert.throws(()=>checkCycle(manifest,{...prior,coverage},now));
});
test('reject missing or duplicate regions, incorrect totals and changed expiry',()=>{
  for(const changes of [{totalChargers:6},{totalStations:2},{regions:[]},{freshnessThresholdSeconds:900},
    {regions:[manifest.regions[0],manifest.regions[0]],totalStations:2,totalChargers:4}])
    assert.throws(()=>checkCycle({...manifest,...changes},prior,now));
});
