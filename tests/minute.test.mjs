import test from 'node:test';
import assert from 'node:assert/strict';
import {localDb} from './support/local-db.mjs';
import {pack,openGroup} from '../lib/patch.js';
import {batchReader,head,readGroup,diagnostics} from '../lib/minute-store.js';
import {collectMinute,parsePage} from '../lib/collect-minute.js';
import {workerHandler} from '../worker.js';

const epoch=Date.parse('2026-12-27T14:58:00Z');
const tag=n=>'S'+String(n).padStart(2,'0');
const kst=t=>new Date(t+32400000).toISOString().slice(0,19).replace(/\D/g,'');
const groups={column:id=>/^S\d\d$/.test(id)?'g'+id.slice(1):null,accepts:(_,c)=>c==='01'};
const row=(n=3,t=epoch+60000,status='3')=>({statId:tag(n),chgerId:'01',stat:status,statUpdDt:kst(t)});
const page=(rows,pageNo=1,totalCount=rows.length)=>({resultCode:'00',items:{item:rows},pageNo,totalCount});
function setup(){
  const db=localDb();
  for(let n=1;n<=32;n++){
    db.prepare("INSERT INTO status_patch(slot,kind,generation,seq,coverage,payload) VALUES(?,'BASE','v1',0,?,?)")
      .bind(n,epoch/1000,pack([[tag(n),'01','11','2',epoch/1000-500,epoch/1000]])).run();
  }
  const tick=(n,rows=[],args={})=>collectMinute({db,groups,serviceKey:'fixture',limit:10000,scheduledTime:epoch+60000*n,
    now:()=>epoch+60000*n+1000,fetcher:async()=>Response.json(page(rows)),...args});
  return {db,tick};
}
test('fixed records preserve alphanumeric IDs, zeros and charger boundaries',()=>{
  const group=openGroup(pack([['01','00A','11','2',9,10],['1','01','41','3',8,10],['01','0','11','9',0,10]]));
  assert.deepEqual(group.station('01').chargers.map(x=>x.id),['0','00A']);
  assert.equal(group.station('1').regionCode,'41');
  assert.throws(()=>group.station('0'),/NOT_FOUND/);
  group.apply([['01','00A','4',8,12]]);
  assert.equal(group.station('01').chargers[1].status,'2');
  assert.throws(()=>group.apply([['01','00A','4',9,13]]),/STATUS_CONFLICT/);
  assert.throws(()=>group.apply([['01','A','2',10,11]]),/NEW_CHARGER/);
});
test('D1 batch reader merges only unmerged groups, caches without refreshing observedAt',async()=>{
  const {db,tick}=setup();
  const result=await tick(1,[row(),row()]);
  assert.equal(result.changes,1);assert.equal(result.period,2);
  assert.equal((await tick(1)).result,'duplicate');
  const read=batchReader(db,groups,()=>epoch+61000);
  const first=await read(['S03','S02']);
  assert.equal(first.stations[0].chargers[0].status,'3');
  assert.equal(first.stations[1].chargers[0].observedAt,new Date(epoch).toISOString());
  const before=db.queries;
  await read(['S03']);assert.equal(db.queries,before+1);
  await assert.rejects(()=>read(['S03','S03']),/INVALID_REQUEST/);
  await assert.rejects(()=>read(['X']),/NOT_FOUND/);
  await tick(2);
  assert.equal((await diagnostics(db,epoch+121000)).last.used,1);
  await tick(3);
  const third=await readGroup(db,'g03',await head(db));
  assert.equal(third.station('S03').chargers[0].status,'3');
});
test('pagination failure and partial execution do not advance coverage, call ledger persists',async()=>{
  const {db,tick}=setup();
  let called=0;
  await assert.rejects(()=>tick(1,[],{pageSize:1,fetcher:async url=>{
    assert.equal(url.searchParams.get('period'),'2');
    return Response.json(page([row()],++called,called===1?2:3));
  }}),/TOTAL_CHANGED/);
  assert.equal((await head(db)).seq,0);
  assert.equal((await diagnostics(db)).last.calls,2);
  assert.equal((await tick(3,[],{pageSize:1,fetcher:async url=>{
    const n=Number(url.searchParams.get('pageNo'));return Response.json(page([row(n)],n,2))
  }})).period,4);
  assert.equal((await head(db)).seq,1);
  await assert.rejects(()=>tick(14),/FULL_REFRESH_REQUIRED/);
  await assert.rejects(()=>batchReader(db,groups,()=>epoch+900000)(['S01']),/COVERAGE_STALE/);
});
test('bad origin, unknown mapping, invalid time, over budget and conflicting rows fail closed',async()=>{
  const {db,tick}=setup();
  await assert.rejects(()=>tick(1,[{...row(),statId:'XXX'}]),/MAPPING_REQUIRED/);
  await assert.rejects(()=>tick(2,[{...row(),statUpdDt:'invalid'}]),/INVALID_CHANGE/);
  await assert.rejects(()=>tick(3,[row(),row(3,epoch+60000,'2')]),/STATUS_CONFLICT/);
  await assert.rejects(()=>tick(4,[],{limit:2}),/BUDGET_OR_LEASE/);
  assert.equal((await head(db)).seq,0);
  const handle=workerHandler({EV_DB:db,EV_GROUP_READS:'true'},null,null,groups);
  const request=(query,origin='https://ev.softm.net')=>handle(new Request('https://test/api/status/batch?'+query,{headers:{origin}}));
  assert.equal((await request('ids=S01','https://invalid.example')).status,403);
  assert.equal((await request('ids=S01&foo=1')).status,400);
  db.sql.exec('UPDATE status_patch SET coverage='+Math.floor(Date.now()/1000));
  const ok=await request('ids=S01,S03');assert.equal(ok.status,200);
  assert.equal((await ok.json()).stations.length,2);
  assert.equal((await request('ids=X')).status,404);
});
test('64-slot wrap, 32-group rotation and detection of missing slots',async()=>{
  const {db,tick}=setup();
  for(let n=1;n<=72;n++)await tick(n,[row(17,epoch+n*60000,n%2?'3':'2')]);
  assert.equal(db.prepare('SELECT count(*) AS n FROM status_patch').first().n,96);
  const latest=await head(db);
  assert.equal(latest.seq,72);
  const out=await readGroup(db,'g17',latest);
  assert.equal(out.station('S17').chargers[0].status,'2');
  db.sql.exec("DELETE FROM status_patch WHERE seq=69 AND kind='DELTA'");
  await assert.rejects(()=>readGroup(db,'g17',latest),/PATCH_GAP/);
});
test('an older run cannot publish after a newer owner or on a partially failed batch',async()=>{
  const {db,tick}=setup();
  await assert.rejects(()=>tick(1,[],{fetcher:async()=>{await tick(2);return Response.json(page([row()]))}}));
  assert.equal((await head(db)).seq,1);
  db.sql.exec("CREATE TRIGGER test_fail BEFORE UPDATE OF payload ON status_patch BEGIN SELECT RAISE(ABORT,'fixture'); END;");
  await assert.rejects(()=>tick(3),/COLLECT_FAILED/);
  assert.equal((await head(db)).seq,1);
  assert.equal(db.prepare('SELECT COUNT(*) n FROM status_patch').first().n,33);
});
test('XML identity, zero changes, errors and invalid counts',()=>{
  assert.equal(parsePage('<response><header><resultCode>00</resultCode><pageNo>1</pageNo><totalCount>1</totalCount></header><body><items><item><chgerId>01</chgerId></item></items></body></response>',1,9999).rows[0].chgerId,'01');
  assert.deepEqual(parsePage(JSON.stringify(page([])),1,9999).rows,[]);
  assert.throws(()=>parsePage(JSON.stringify(page([],1,1)),1,9999),/INCOMPLETE_PAGE/);
  assert.throws(()=>parsePage('{"resultCode":"22"}',1,9999),/DAILY_LIMIT/);
});
test('rejects overlapping pages, strict generation mismatch and expired or blocked upstream requests',async()=>{
  const {db,tick}=setup();
  const fetcher=async url=>{
    const n=Number(url.searchParams.get('pageNo'));
    assert.equal(url.searchParams.get('serviceKey'),'a+b/');
    return Response.json(page([row(1)],n,2));
  };
  await assert.rejects(()=>tick(1,[],{pageSize:1,fetcher,serviceKey:'a%2Bb%2F'}),/OVERLAPPING_PAGES/);
  await assert.rejects(()=>tick(2,[],{fetcher:async()=>{throw Error('timeout')}}),/COLLECT_FAILED/);
  await assert.rejects(()=>tick(3,[],{fetcher:async()=>new Response('',{status:403})}),/UPSTREAM_ERROR/);
  assert.equal((await head(db)).seq,0);
  const read=batchReader(db,groups,()=>epoch+60000,'v2');
  await assert.rejects(()=>read(['S01']),/GENERATION_MISMATCH/);
  assert.equal(parsePage(JSON.stringify({resultCode:'00',pageNo:2,totalCount:3,items:{item:row()}}),2,2,3).rows.length,1);
});
test('shared DELTA scan respects independent cursors, cached subsets and slot wrap',async()=>{
  const {db,tick}=setup();
  for(let n=1;n<=68;n++)await tick(n,[1,3,5,9,11,16,24,32].map(i=>row(i,epoch+n*60000,(i+n)%2?'3':'2')));
  let scans=0;
  const meter={prepare(sql){if(sql.includes("kind='DELTA'"))scans++;return db.prepare(sql)}};
  const clock=()=>epoch+68*60000;
  const read=batchReader(meter,groups,clock);
  const ids=[1,3,5,9,11,16,24,32].map(tag);
  const a=await read(ids);
  assert.ok(scans<=3, 'scan shared windows once');
  for(const s of a.stations){
    const expected=await readGroup(db,groups.column(s.stationId),await head(db));
    assert.deepEqual(s,expected.station(s.stationId));
    assert.equal(s.chargers[0].status,Number(s.stationId.slice(1))%2?'3':'2');
  }
  const before=scans;
  await read(ids.slice(1,4));
  assert.equal(scans,before);
  await read([ids[0],'S06','S07']);
  assert.ok(scans>before);
  db.sql.exec("DELETE FROM status_patch WHERE kind='DELTA' AND seq=64");
  const empty=batchReader(db,groups,clock);
  await assert.rejects(()=>empty(ids),/PATCH_GAP/);
  assert.equal((await empty(['S01'])).stations.length,1);
});
