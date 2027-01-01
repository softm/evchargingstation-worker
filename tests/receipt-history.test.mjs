import {test} from 'node:test';
import assert from 'node:assert/strict';
import {freshness, retainReceipts, verifyReceipts, extendComparison, requireDay} from '../scripts/gate.mjs';

function append(rows,i,event='schedule',patch={}){
  const coverage=new Date(Date.UTC(2026,11,28,0,i*5)).toISOString();
  const row={run:String(i),event,coverage,day:coverage.slice(0,10),used:i+1,originCalls:1,
    outcome:'success',published:true,comparison:{ok:true,coverage},...patch};
  row.comparisonSince=extendComparison(row,rows.at(-1));
  return retainReceipts(rows,row);
}

test('dispatches preserve scheduled evidence and the latest real comparison',()=>{
  let rows=[];
  for(let i=0;i<=288;i++){
    rows=append(rows,i,[0,120,240].includes(i)?'schedule':i%2?'workflow_dispatch':'push');
    assert(rows.length<=4);
    if(i<240)assert.throws(()=>verifyReceipts(rows));
    else verifyReceipts(rows);
    if(i<288)assert.throws(()=>requireDay(rows));
  }
  assert.deepEqual(rows.map(r=>r.run),['0','120','240','288']);
  requireDay(rows);
  const failed=append(rows,289,'workflow_dispatch',{comparison:{ok:false}});
  verifyReceipts(failed);
  assert.throws(()=>requireDay(failed));
  assert.throws(()=>requireDay(append(failed,290)));
  assert.throws(()=>requireDay(append(rows,291,'workflow_dispatch')));
});

test('legacy cache, retry, bad publication, ledger and timestamp cannot manufacture evidence',()=>{
  const legacy=[append([],0)[0],append([],1,'push')[0],append([],2)[0]];
  const two=append(legacy,3,'workflow_dispatch');
  assert.throws(()=>verifyReceipts(two));
  assert.throws(()=>verifyReceipts(append(two,4,'schedule',{run:'0'})));
  const three=append(two,4);
  verifyReceipts(three);
  assert.throws(()=>verifyReceipts([...three,{...three[1],used:6,coverage:append([],5)[0].coverage}]));
  for(const patch of [{published:false},{originCalls:0},{used:5},{coverage:three.at(-1).coverage},{outcome:'failure'}]){
    const rows=append(three,5,'schedule',patch);
    assert.throws(()=>verifyReceipts(append(rows,6,'workflow_dispatch')));
  }
  assert.deepEqual(append(three,5).map(r=>r.run),['2','4','5']);
});

test('freshness requires a day of real verified publications, independent of comparison',()=>{
  const start=Date.parse('2027-01-01T00:00:00Z');
  const item=i=>({run:String(i),coverage:new Date(start+i*300000).toISOString(),
    published:true,originCalls:2,outcome:'success',comparison:{ok:false}});
  let prev;
  for(let i=0;i<=288;i++){
    const row=item(i);
    row.freshness=freshness(row,prev,start+i*300000+160000,'rev');
    assert.equal(row.freshness.count,i+1);
    assert.equal(row.freshness.elapsedMs,i*300000);
    prev=row;
  }
  assert.equal(prev.freshness.maxAgeMs,460000);
  assert.equal(prev.freshness.maxGapMs,300000);
  const last=Date.parse(prev.coverage);
  const next=item(289);
  const verify=(time,patch={},rev='rev')=>freshness({...next,...patch},prev,last+time,rev);
  assert.equal(verify(599999).count,290);
  assert.equal(verify(600000).expired,true);
  assert.equal(verify(600001).count,1);
  assert.equal(verify(600001).elapsedMs,0);
  assert.equal(verify(500000,{},'new').count,1);
  assert.equal(verify(500000,{run:prev.run}).count,1);
  assert.equal(verify(900000),null);
  for(const patch of [{published:false},{originCalls:0},{outcome:'failure'},{coverage:'invalid'}])
    assert.equal(verify(500000,patch),null);
  assert.equal(freshness(next,undefined,last+500000,'rev').count,1);
});
