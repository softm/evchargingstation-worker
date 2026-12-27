import {test} from 'node:test';
import assert from 'node:assert/strict';
import {partition, shard} from '../scripts/status-shards.mjs';

const stamp='2026-10-21T10:00:00Z';
const id='SE000014';
function snapshot(complete) {
  return partition({regions:[{regionCode:'11',complete,statusCoverageAt:stamp}],
    stations:[[id,'11',null,null,null,null,null,'SE',[['01','04',50,'2',null]]]]});
}

test('status-v1 file names and registration records remain compatible with both Workers',()=>{
  assert.equal(shard(id),'f5');
  assert.equal(shard('ME000001'),'99');
  assert.deepEqual(snapshot(true).get('f5')[id],['11','SE',stamp,[['01','2',null]]]);
  assert.equal(snapshot(false).get('f5')[id][2],null);
});
